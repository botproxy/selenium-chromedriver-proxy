// proxy-hop: a local HTTP proxy that adds BotProxy credentials to every
// request on its way upstream.
//
// Chrome cannot be given proxy credentials on the command line and, since
// Chrome 142, cannot be given an extension that supplies them either. This
// listens on localhost without authentication -- which Chrome is happy to use
// -- and forwards to x.botproxy.net with the Proxy-Authorization header
// attached.
package main

import (
	"bufio"
	"encoding/base64"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
)

const defaultUpstream = "x.botproxy.net:8080"

type config struct {
	Listen      string `json:"listen"`
	Upstream    string `json:"upstream"`
	Username    string `json:"username"`
	Password    string `json:"password"`
	Country     string `json:"country"`
	Location    string `json:"location"`
	Residential string `json:"residential"`
	Session     string `json:"session"`
	Verbose     bool   `json:"verbose"`
}

// buildUsername assembles the username BotProxy reads its instructions from:
//
//	<login>[+<selector>][+<session>]
//
// The selector is a country, a location or a residential request, and
// residential wins over location, which wins over country -- silently
// downgrading a residential request to a datacenter exit would bill traffic
// nobody asked for. A session with no geography still needs the empty middle
// field, because the server splits on "+" and reads the session from index 2.
func buildUsername(c config) string {
	selector := ""
	switch {
	case c.Residential != "":
		if strings.EqualFold(c.Residential, "true") || c.Residential == "*" {
			selector = "RS"
		} else {
			selector = "RS-" + strings.ToUpper(c.Residential)
		}
	case c.Location != "":
		// Location codes carry the "-" that tells them apart from countries.
		selector = strings.ToLower(c.Location)
	case c.Country != "":
		selector = strings.ToUpper(c.Country)
	}
	if c.Session != "" {
		return fmt.Sprintf("%s+%s+%s", c.Username, selector, c.Session)
	}
	if selector != "" {
		return c.Username + "+" + selector
	}
	return c.Username
}

// botproxyHint explains the account-level status codes BotProxy answers with,
// so a refusal reads as a refusal instead of "the browser could not connect".
func botproxyHint(code int) string {
	switch code {
	case 401:
		return "bad proxy credentials -- check username and password"
	case 402:
		return "subscription suspended, or residential balance exhausted"
	case 403:
		return "proxy user auto-disabled by the success-rate guard"
	case 407:
		return "credentials missing or malformed"
	case 555:
		return "blacklisted site or port, or a free-trial restriction"
	case 556:
		return "blocked by one of your own request filters"
	}
	return ""
}

type hop struct {
	upstream  string
	auth      string
	verbose   bool
	transport *http.Transport
}

func (h *hop) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodConnect {
		h.connect(w, r)
		return
	}
	h.plain(w, r)
}

// connect splices an HTTPS tunnel. The credentials go out once, in the CONNECT
// itself; everything after that is opaque bytes in both directions.
func (h *hop) connect(w http.ResponseWriter, r *http.Request) {
	hijacker, ok := w.(http.Hijacker)
	if !ok {
		http.Error(w, "hijacking not supported", http.StatusInternalServerError)
		return
	}

	up, err := net.DialTimeout("tcp", h.upstream, 30*time.Second)
	if err != nil {
		log.Printf("upstream dial failed: %v", err)
		http.Error(w, "cannot reach the proxy", http.StatusBadGateway)
		return
	}

	req := fmt.Sprintf(
		"CONNECT %s HTTP/1.1\r\nHost: %s\r\nProxy-Authorization: %s\r\nProxy-Connection: Keep-Alive\r\n\r\n",
		r.Host, r.Host, h.auth,
	)
	if _, err := up.Write([]byte(req)); err != nil {
		up.Close()
		http.Error(w, "cannot reach the proxy", http.StatusBadGateway)
		return
	}

	// Buffered: the reader may pull the first bytes of tunnel payload along
	// with the response head, so the splice below has to start from it and
	// not from the raw connection.
	upBuf := bufio.NewReader(up)
	resp, err := http.ReadResponse(upBuf, r)
	if err != nil {
		up.Close()
		http.Error(w, "no answer from the proxy", http.StatusBadGateway)
		return
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 4096))
		resp.Body.Close()
		up.Close()
		if hint := botproxyHint(resp.StatusCode); hint != "" {
			log.Printf("proxy refused CONNECT %s: %d -- %s", r.Host, resp.StatusCode, hint)
		} else {
			log.Printf("proxy refused CONNECT %s: %d %s", r.Host, resp.StatusCode, strings.TrimSpace(string(body)))
		}
		// Pass the real code on rather than flattening it to 502: the browser
		// shows it, and the customer can look it up.
		http.Error(w, strings.TrimSpace(string(body)), resp.StatusCode)
		return
	}

	client, _, err := hijacker.Hijack()
	if err != nil {
		up.Close()
		return
	}
	if _, err := client.Write([]byte("HTTP/1.1 200 Connection Established\r\n\r\n")); err != nil {
		client.Close()
		up.Close()
		return
	}
	if h.verbose {
		log.Printf("CONNECT %s", r.Host)
	}

	go func() {
		io.Copy(up, client)
		up.Close()
	}()
	io.Copy(client, upBuf)
	client.Close()
}

// plain forwards an ordinary http:// request. The transport carries the
// credentials in its proxy URL and pools upstream connections.
func (h *hop) plain(w http.ResponseWriter, r *http.Request) {
	out := r.Clone(r.Context())
	out.RequestURI = ""
	if out.URL.Scheme == "" {
		out.URL.Scheme = "http"
	}
	if out.URL.Host == "" {
		out.URL.Host = r.Host
	}
	out.Header.Del("Proxy-Connection")
	out.Header.Del("Proxy-Authorization")

	resp, err := h.transport.RoundTrip(out)
	if err != nil {
		log.Printf("upstream request failed: %v", err)
		http.Error(w, "cannot reach the proxy", http.StatusBadGateway)
		return
	}
	defer resp.Body.Close()

	if hint := botproxyHint(resp.StatusCode); hint != "" {
		log.Printf("proxy answered %d for %s -- %s", resp.StatusCode, out.URL, hint)
	} else if h.verbose {
		log.Printf("%s %s -> %d", r.Method, out.URL, resp.StatusCode)
	}

	for k, vs := range resp.Header {
		for _, v := range vs {
			w.Header().Add(k, v)
		}
	}
	w.WriteHeader(resp.StatusCode)
	io.Copy(w, resp.Body)
}

func load() config {
	cfg := config{Listen: "127.0.0.1:8888", Upstream: defaultUpstream}

	// The config file is read first so that flags and environment can
	// override single fields of it rather than replacing the whole thing.
	path := "proxyhop.json"
	for i, a := range os.Args[1:] {
		if a == "-config" || a == "--config" {
			if i+2 <= len(os.Args)-1 {
				path = os.Args[i+2]
			}
		} else if strings.HasPrefix(a, "-config=") || strings.HasPrefix(a, "--config=") {
			path = a[strings.Index(a, "=")+1:]
		}
	}
	if data, err := os.ReadFile(path); err == nil {
		if err := json.Unmarshal(data, &cfg); err != nil {
			log.Fatalf("%s: %v", path, err)
		}
	} else if !os.IsNotExist(err) {
		log.Fatalf("%s: %v", path, err)
	}

	if v := os.Getenv("BOTPROXY_USERNAME"); v != "" {
		cfg.Username = v
	}
	if v := os.Getenv("BOTPROXY_PASSWORD"); v != "" {
		cfg.Password = v
	}

	flag.String("config", path, "path to a JSON config file")
	listen := flag.String("listen", cfg.Listen, "address to listen on")
	upstream := flag.String("upstream", cfg.Upstream, "BotProxy endpoint")
	username := flag.String("user", cfg.Username, "BotProxy proxy user")
	password := flag.String("pass", cfg.Password, "BotProxy proxy user password")
	country := flag.String("country", cfg.Country, "two-letter country code, e.g. US")
	location := flag.String("location", cfg.Location, "location code, e.g. us-ny")
	residential := flag.String("residential", cfg.Residential, `"true" for any region, or a country code`)
	session := flag.String("session", cfg.Session, "session id -- the same id keeps the same exit IP")
	verbose := flag.Bool("v", cfg.Verbose, "log every request")
	flag.Parse()

	cfg.Listen, cfg.Upstream = *listen, *upstream
	cfg.Username, cfg.Password = *username, *password
	cfg.Country, cfg.Location = *country, *location
	cfg.Residential, cfg.Session = *residential, *session
	cfg.Verbose = *verbose
	return cfg
}

func main() {
	log.SetFlags(log.Ltime)
	cfg := load()
	if cfg.Username == "" || cfg.Password == "" {
		log.Fatal("no credentials: set them in proxyhop.json, in BOTPROXY_USERNAME / " +
			"BOTPROXY_PASSWORD, or with -user and -pass")
	}

	username := buildUsername(cfg)
	auth := "Basic " + base64.StdEncoding.EncodeToString([]byte(username+":"+cfg.Password))

	proxyURL := &url.URL{
		Scheme: "http",
		Host:   cfg.Upstream,
		User:   url.UserPassword(username, cfg.Password),
	}
	h := &hop{
		upstream: cfg.Upstream,
		auth:     auth,
		verbose:  cfg.Verbose,
		transport: &http.Transport{
			Proxy:               http.ProxyURL(proxyURL),
			MaxIdleConnsPerHost: 32,
			IdleConnTimeout:     90 * time.Second,
		},
	}

	log.Printf("listening on %s", cfg.Listen)
	log.Printf("upstream %s as %s", cfg.Upstream, username)
	srv := &http.Server{Addr: cfg.Listen, Handler: h}
	log.Fatal(srv.ListenAndServe())
}
