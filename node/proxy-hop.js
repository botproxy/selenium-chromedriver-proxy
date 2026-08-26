#!/usr/bin/env node
// proxy-hop: a local HTTP proxy that adds BotProxy credentials to every
// request on its way upstream.
//
// Chrome cannot be given proxy credentials on the command line and, since
// Chrome 142, cannot be given an extension that supplies them either. This
// listens on localhost without authentication -- which Chrome is happy to use
// -- and forwards to x.botproxy.net with the Proxy-Authorization header
// attached.
//
// No dependencies: node core only.

'use strict';

const fs = require('fs');
const net = require('net');
const http = require('http');

const DEFAULT_UPSTREAM = 'x.botproxy.net:8080';

// The account-level status codes BotProxy answers with, so a refusal reads as
// a refusal instead of "the browser could not connect".
const HINTS = {
  401: 'bad proxy credentials -- check username and password',
  402: 'subscription suspended, or residential balance exhausted',
  403: 'proxy user auto-disabled by the success-rate guard',
  407: 'credentials missing or malformed',
  555: 'blacklisted site or port, or a free-trial restriction',
  556: 'blocked by one of your own request filters',
};

// Assembles the username BotProxy reads its instructions from:
//
//     <login>[+<selector>][+<session>]
//
// The selector is a country, a location or a residential request, and
// residential wins over location, which wins over country -- silently
// downgrading a residential request to a datacenter exit would bill traffic
// nobody asked for. A session with no geography still needs the empty middle
// field, because the server splits on "+" and reads the session from index 2.
function buildUsername(cfg) {
  let selector = '';
  const res = cfg.residential;
  if (res) {
    selector = res === true || String(res).toLowerCase() === 'true' || res === '*'
      ? 'RS'
      : 'RS-' + String(res).toUpperCase();
  } else if (cfg.location) {
    // Location codes carry the "-" that tells them apart from countries.
    selector = String(cfg.location).toLowerCase();
  } else if (cfg.country) {
    selector = String(cfg.country).toUpperCase();
  }
  if (cfg.session) return `${cfg.username}+${selector}+${cfg.session}`;
  if (selector) return `${cfg.username}+${selector}`;
  return cfg.username;
}

function loadConfig(argv) {
  const flags = {};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (!arg.startsWith('--')) continue;
    const eq = arg.indexOf('=');
    if (eq !== -1) flags[arg.slice(2, eq)] = arg.slice(eq + 1);
    else if (argv[i + 1] && !argv[i + 1].startsWith('--')) flags[arg.slice(2)] = argv[++i];
    else flags[arg.slice(2)] = true;
  }

  // The config file is read first so flags and environment override single
  // fields of it rather than replacing the whole thing.
  let cfg = { listen: '127.0.0.1:8888', upstream: DEFAULT_UPSTREAM };
  const path = flags.config || 'proxyhop.json';
  try {
    Object.assign(cfg, JSON.parse(fs.readFileSync(path, 'utf8')));
  } catch (err) {
    if (err.code !== 'ENOENT' || flags.config) throw err;
  }

  if (process.env.BOTPROXY_USERNAME) cfg.username = process.env.BOTPROXY_USERNAME;
  if (process.env.BOTPROXY_PASSWORD) cfg.password = process.env.BOTPROXY_PASSWORD;

  if (flags.listen) cfg.listen = flags.listen;
  if (flags.upstream) cfg.upstream = flags.upstream;
  if (flags.user) cfg.username = flags.user;
  if (flags.pass) cfg.password = flags.pass;
  if (flags.country) cfg.country = flags.country;
  if (flags.location) cfg.location = flags.location;
  if (flags.residential) cfg.residential = flags.residential;
  if (flags.session) cfg.session = flags.session;
  if (flags.v || flags.verbose) cfg.verbose = true;
  return cfg;
}

function splitHostPort(value, fallbackPort) {
  const idx = value.lastIndexOf(':');
  if (idx === -1) return { host: value, port: fallbackPort };
  return { host: value.slice(0, idx), port: parseInt(value.slice(idx + 1), 10) };
}

function main() {
  const cfg = loadConfig(process.argv.slice(2));
  if (!cfg.username || !cfg.password) {
    console.error('no credentials: set them in proxyhop.json, in BOTPROXY_USERNAME / ' +
      'BOTPROXY_PASSWORD, or with --user and --pass');
    process.exit(1);
  }

  const username = buildUsername(cfg);
  const auth = 'Basic ' + Buffer.from(`${username}:${cfg.password}`).toString('base64');
  const up = splitHostPort(cfg.upstream, 8080);
  const listen = splitHostPort(cfg.listen, 8888);
  const agent = new http.Agent({ keepAlive: true, maxSockets: 64 });

  // Ordinary http:// requests: rewritten upstream with the credentials
  // attached, over a pooled connection.
  const server = http.createServer((req, res) => {
    const headers = Object.assign({}, req.headers);
    delete headers['proxy-connection'];
    delete headers['proxy-authorization'];
    headers['proxy-authorization'] = auth;

    const upReq = http.request(
      { host: up.host, port: up.port, method: req.method, path: req.url, headers, agent },
      (upRes) => {
        if (HINTS[upRes.statusCode]) {
          console.error(`proxy answered ${upRes.statusCode} for ${req.url} -- ${HINTS[upRes.statusCode]}`);
        } else if (cfg.verbose) {
          console.error(`${req.method} ${req.url} -> ${upRes.statusCode}`);
        }
        res.writeHead(upRes.statusCode, upRes.headers);
        upRes.pipe(res);
      }
    );
    upReq.on('error', (err) => {
      console.error(`upstream request failed: ${err.message}`);
      res.writeHead(502).end('cannot reach the proxy');
    });
    req.pipe(upReq);
  });

  // HTTPS: the credentials go out once, in the CONNECT itself; everything
  // after that is opaque bytes spliced in both directions.
  server.on('connect', (req, client, head) => {
    const upSock = net.connect(up.port, up.host, () => {
      upSock.write(
        `CONNECT ${req.url} HTTP/1.1\r\nHost: ${req.url}\r\n` +
        `Proxy-Authorization: ${auth}\r\nProxy-Connection: Keep-Alive\r\n\r\n`
      );
    });

    let buf = Buffer.alloc(0);
    const onData = (chunk) => {
      buf = Buffer.concat([buf, chunk]);
      const end = buf.indexOf('\r\n\r\n');
      if (end === -1) return;                       // response head still arriving
      upSock.removeListener('data', onData);

      const statusLine = buf.subarray(0, buf.indexOf('\r\n')).toString();
      const status = parseInt(statusLine.split(' ')[1], 10);
      // Bytes past the head already belong to the tunnel.
      const rest = buf.subarray(end + 4);

      if (status !== 200) {
        const hint = HINTS[status];
        console.error(`proxy refused CONNECT ${req.url}: ${status}` + (hint ? ` -- ${hint}` : ''));
        // Pass the real code on rather than flattening it to 502: the browser
        // shows it, and the customer can look it up.
        client.write(`HTTP/1.1 ${status} ${statusLine.split(' ').slice(2).join(' ') || 'Proxy Error'}\r\n\r\n`);
        client.end();
        upSock.end();
        return;
      }

      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      if (cfg.verbose) console.error(`CONNECT ${req.url}`);
      if (rest.length) client.write(rest);
      if (head && head.length) upSock.write(head);
      upSock.pipe(client);
      client.pipe(upSock);
    };

    upSock.on('data', onData);
    upSock.on('error', (err) => {
      console.error(`upstream dial failed: ${err.message}`);
      client.end('HTTP/1.1 502 Bad Gateway\r\n\r\n');
    });
    client.on('error', () => upSock.destroy());
  });

  server.listen(listen.port, listen.host, () => {
    console.error(`listening on ${cfg.listen}`);
    console.error(`upstream ${cfg.upstream} as ${username}`);
  });
}

if (require.main === module) main();

module.exports = { buildUsername };
