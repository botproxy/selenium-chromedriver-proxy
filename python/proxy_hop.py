#!/usr/bin/env python3
"""proxy-hop: a local HTTP proxy that adds BotProxy credentials to every
request on its way upstream.

Chrome cannot be given proxy credentials on the command line and, since Chrome
142, cannot be given an extension that supplies them either. This listens on
localhost without authentication -- which Chrome is happy to use -- and
forwards to x.botproxy.net with the Proxy-Authorization header attached.

Standard library only, Python 3.8+.
"""

import argparse
import asyncio
import base64
import json
import os
import sys

DEFAULT_UPSTREAM = "x.botproxy.net:8080"

#: The account-level status codes BotProxy answers with, so a refusal reads as
#: a refusal instead of "the browser could not connect".
HINTS = {
    401: "bad proxy credentials -- check username and password",
    402: "subscription suspended, or residential balance exhausted",
    403: "proxy user auto-disabled by the success-rate guard",
    407: "credentials missing or malformed",
    555: "blacklisted site or port, or a free-trial restriction",
    556: "blocked by one of your own request filters",
}

#: Headers that belong to this hop and must not be passed along.
HOP_BY_HOP = (b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive")


def build_username(username, country=None, location=None, residential=None, session=None):
    """Assemble the username BotProxy reads its instructions from::

        <login>[+<selector>][+<session>]

    The selector is a country, a location or a residential request. Residential
    wins over location, which wins over country -- silently downgrading a
    residential request to a datacenter exit would bill traffic nobody asked
    for. A session with no geography still needs the empty middle field,
    because the server splits on "+" and reads the session from index 2.

    >>> build_username("pxu1000-0", country="us")
    'pxu1000-0+US'
    >>> build_username("pxu1000-0", location="us-fl", session="42")
    'pxu1000-0+us-fl+42'
    >>> build_username("pxu1000-0", session="42")
    'pxu1000-0++42'
    >>> build_username("pxu1000-0", residential=True)
    'pxu1000-0+RS'
    >>> build_username("pxu1000-0", residential="us")
    'pxu1000-0+RS-US'
    """
    if residential:
        if residential is True or str(residential).lower() == "true" or residential == "*":
            selector = "RS"
        else:
            selector = "RS-%s" % str(residential).upper()
    elif location:
        # Location codes carry the "-" that tells them apart from countries.
        selector = str(location).lower()
    elif country:
        selector = str(country).upper()
    else:
        selector = ""

    if session:
        return "%s+%s+%s" % (username, selector, session)
    if selector:
        return "%s+%s" % (username, selector)
    return username


def log(message):
    print(message, file=sys.stderr, flush=True)


class Hop:
    def __init__(self, upstream, auth, verbose=False):
        self.host, _, port = upstream.rpartition(":")
        self.port = int(port)
        self.auth = auth.encode()
        self.verbose = verbose

    async def __call__(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=60)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            writer.close()
            return

        method, _, rest = head.partition(b" ")
        target = rest.partition(b" ")[0]
        try:
            if method.upper() == b"CONNECT":
                await self.connect(target.decode(), reader, writer)
            else:
                await self.plain(head, reader, writer)
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def dial(self):
        return await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=30
        )

    async def connect(self, target, reader, writer):
        """Splice an HTTPS tunnel. The credentials go out once, in the CONNECT
        itself; everything after that is opaque bytes in both directions."""
        try:
            up_reader, up_writer = await self.dial()
        except (OSError, asyncio.TimeoutError) as err:
            log("upstream dial failed: %s" % err)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return

        up_writer.write(
            b"CONNECT %s HTTP/1.1\r\nHost: %s\r\nProxy-Authorization: %s\r\n"
            b"Proxy-Connection: Keep-Alive\r\n\r\n"
            % (target.encode(), target.encode(), self.auth)
        )
        await up_writer.drain()

        try:
            up_head = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=60)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            up_writer.close()
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return

        status_line = up_head.split(b"\r\n", 1)[0]
        parts = status_line.split(b" ")
        status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 502
        if status != 200:
            hint = HINTS.get(status)
            log("proxy refused CONNECT %s: %d%s" % (target, status, " -- " + hint if hint else ""))
            # Pass the real code on rather than flattening it to 502: the
            # browser shows it, and the customer can look it up.
            writer.write(status_line + b"\r\n\r\n")
            up_writer.close()
            return

        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        if self.verbose:
            log("CONNECT %s" % target)
        await self.splice(reader, writer, up_reader, up_writer)

    async def plain(self, head, reader, writer):
        """Forward an ordinary http:// request.

        The request goes upstream with `Connection: close`, so the end of the
        response is simply the end of the stream and no body framing has to be
        parsed here. That costs one upstream connection per plain request --
        irrelevant for a browser, which sends everything over CONNECT.
        """
        try:
            up_reader, up_writer = await self.dial()
        except (OSError, asyncio.TimeoutError) as err:
            log("upstream dial failed: %s" % err)
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            return

        lines = head.split(b"\r\n")
        kept = [lines[0]]
        for line in lines[1:]:
            if not line:
                continue
            if line.split(b":", 1)[0].strip().lower() in HOP_BY_HOP:
                continue
            kept.append(line)
        kept.append(b"Proxy-Authorization: " + self.auth)
        kept.append(b"Connection: close")
        up_writer.write(b"\r\n".join(kept) + b"\r\n\r\n")
        await up_writer.drain()

        if self.verbose:
            log(lines[0].decode(errors="replace"))
        await self.splice(reader, writer, up_reader, up_writer)

    async def splice(self, reader, writer, up_reader, up_writer):
        async def pump(src, dst):
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                try:
                    dst.close()
                except OSError:
                    pass

        await asyncio.gather(
            pump(reader, up_writer),
            pump(up_reader, writer),
            return_exceptions=True,
        )


def load_config(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", default="proxyhop.json", help="path to a JSON config file")
    parser.add_argument("--listen", help="address to listen on (default 127.0.0.1:8888)")
    parser.add_argument("--upstream", help="BotProxy endpoint (default %s)" % DEFAULT_UPSTREAM)
    parser.add_argument("--user", help="BotProxy proxy user")
    parser.add_argument("--pass", dest="password", help="BotProxy proxy user password")
    parser.add_argument("--country", help="two-letter country code, e.g. US")
    parser.add_argument("--location", help="location code, e.g. us-ny")
    parser.add_argument("--residential", help='"true" for any region, or a country code')
    parser.add_argument("--session", help="session id -- the same id keeps the same exit IP")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every request")
    args = parser.parse_args(argv)

    # The config file is read first so flags and environment override single
    # fields of it rather than replacing the whole thing.
    cfg = {"listen": "127.0.0.1:8888", "upstream": DEFAULT_UPSTREAM}
    try:
        with open(args.config) as fh:
            cfg.update(json.load(fh))
    except FileNotFoundError:
        if args.config != parser.get_default("config"):
            raise

    for env, key in (("BOTPROXY_USERNAME", "username"), ("BOTPROXY_PASSWORD", "password")):
        if os.environ.get(env):
            cfg[key] = os.environ[env]

    for key, value in (
        ("listen", args.listen), ("upstream", args.upstream),
        ("username", args.user), ("password", args.password),
        ("country", args.country), ("location", args.location),
        ("residential", args.residential), ("session", args.session),
    ):
        if value:
            cfg[key] = value
    if args.verbose:
        cfg["verbose"] = True
    return cfg


async def serve(cfg):
    username = build_username(
        cfg["username"],
        country=cfg.get("country"),
        location=cfg.get("location"),
        residential=cfg.get("residential"),
        session=cfg.get("session"),
    )
    auth = "Basic " + base64.b64encode(
        ("%s:%s" % (username, cfg["password"])).encode()
    ).decode()

    host, _, port = cfg["listen"].rpartition(":")
    server = await asyncio.start_server(
        Hop(cfg["upstream"], auth, cfg.get("verbose", False)), host or "127.0.0.1", int(port)
    )
    log("listening on %s" % cfg["listen"])
    log("upstream %s as %s" % (cfg["upstream"], username))
    async with server:
        await server.serve_forever()


def main():
    cfg = load_config()
    if not cfg.get("username") or not cfg.get("password"):
        sys.exit(
            "no credentials: set them in proxyhop.json, in BOTPROXY_USERNAME / "
            "BOTPROXY_PASSWORD, or with --user and --pass"
        )
    try:
        asyncio.run(serve(cfg))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
