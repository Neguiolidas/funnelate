#!/usr/bin/env python3
"""Tailscale Funnel through the local tailscaled API, without the secret path ever on a command line.
The path is read from a file (root, 0600). Usage (as root):
  tsfunnel.py new-path FILE               create FILE (0600) with a random path; fails if FILE exists
  tsfunnel.py publish PORT FILE TARGET [shared]
                                          publish https://<node>:PORT<path> -> TARGET; fails if PORT is already in use.
                                          With "shared", adds the path next to the ones PORT already publishes, if
                                          port-shareable allows it; the others are compared before and after
  tsfunnel.py remove PORT FILE            remove that path from any host/port it is on (and the port, if left empty)
  tsfunnel.py check PORT FILE TARGET      exit 0 if the path is published and points to TARGET
  tsfunnel.py funnel-allowed PORT         exit 0 if the tailnet allows Funnel for this node on PORT (https, funnel, funnel-ports)
  tsfunnel.py port-free PORT              exit 0 if nothing uses PORT in serve/funnel
  tsfunnel.py port-shareable PORT         exit 0 if PORT is free, or is plain HTTPS web already open on Funnel. A port
                                          that is private to the tailnet never is: Funnel opens a whole port, so sharing
                                          it would put its other paths on the internet
  tsfunnel.py others-to PORT|URL [FILE]   exit 1 if anything in the whole config (Web, TCP/TCPForward, Foreground,
                                          Services or any other field), other than FILE's path handler, points to
                                          PORT on loopback (127.x, ::1, localhost, 0.0.0.0, bare port, any scheme,
                                          with or without a path)
  tsfunnel.py ws-test PORT FILE           resolve the name in PUBLIC DNS (DoH), connect to the public Funnel address
                                          (never the tailnet one) and send a WebSocket upgrade; retries for up to 80 s.
                                          Exit: 0 and "101" = exposed; 1 and the HTTP code = answers but wrong (path or
                                          bridge); 3 and "inconclusive: ..." = no public DNS yet, DoH down or timeout.
                                          Worst case ~105 s: wrap it in an external timeout of 120 s or more.
  tsfunnel.py https-test PORT FILE        the same for http-bridge.py: opens a session through the public address and
                                          reads the greeting of sshd. "ssh" = exposed; same exit codes.
"""
import http.client, ipaddress, json, os, re, secrets, socket, ssl, stat, sys, urllib.parse, urllib.request

SOCK = "/var/run/tailscale/tailscaled.sock"
CAM_RE = re.compile(r"^/[A-Za-z0-9_-]{24,64}$")

def fail(msg, code=2):
    print("tsfunnel: " + msg, file=sys.stderr); sys.exit(code)

class Unix(http.client.HTTPConnection):
    def __init__(self): super().__init__("local-tailscaled.sock", timeout=30)
    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(30); s.connect(SOCK); self.sock = s

def api(method, path, body=None, headers=None):
    c = Unix(); h = {"Host": "local-tailscaled.sock"}; h.update(headers or {})
    c.request(method, "/localapi/v0/" + path, body=body, headers=h)
    r = c.getresponse(); data = r.read(); etag = r.getheader("Etag")
    if r.status != 200: fail(f"{method} {path}: HTTP {r.status} {data[:200]!r}")
    return data, etag

def config():
    data, etag = api("GET", "serve-config")
    cfg = json.loads(data or b"null") or {}
    return cfg, etag

def salvar(cfg, etag):
    api("POST", "serve-config", json.dumps(cfg).encode(), {"If-Match": etag or "", "Content-Type": "application/json"})

def eu():
    return json.loads(api("GET", "status?peers=false")[0]).get("Self") or {}

def host():
    n = (eu().get("DNSName") or "").rstrip(".")
    if not n: fail("no DNSName")
    return n

def ler_caminho(arq):
    st = os.lstat(arq)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or (st.st_mode & 0o077):
        fail(f"{arq} must be a regular root file with mode 0600")
    c = open(arq).read().strip()
    if not CAM_RE.match(c): fail(f"invalid path in {arq}")
    return c

def porta(p):
    if not re.match(r"^(443|8443|10000)$", p): fail("Funnel port: 443, 8443 or 10000")
    return p

def porta_usada(cfg, p):
    if str(p) in (cfg.get("TCP") or {}): return True
    return any(k.endswith(":" + str(p)) for k in (cfg.get("Web") or {}))

def nao_compartilha(cfg, hp, p):
    """why our path cannot go next to what port p already publishes; None if it can (or if p is free)"""
    if any(porta_usada(s or {}, p) for s in (cfg.get("Foreground") or {}).values()):
        return f"port {p} is in use by a foreground serve/funnel session, which would hide our path"
    if not porta_usada(cfg, p): return None
    if (cfg.get("TCP") or {}).get(p) != {"HTTPS": True}: return f"port {p} is in use and is not a plain HTTPS web port"
    if not ((cfg.get("Web") or {}).get(hp) or {}).get("Handlers"): return f"port {p} is in use and has no web path for {hp}"
    if not (cfg.get("AllowFunnel") or {}).get(hp):
        return f"port {p} is served only inside the tailnet; opening Funnel on it would put its other paths on the internet"
    return None

def pode_funnel(p):
    caps = eu().get("CapMap") or {}
    if "https" not in caps: return "HTTPS is not enabled on the tailnet (admin console: DNS > HTTPS Certificates)"
    if "funnel" not in caps: return "Funnel is not allowed for this node (tailnet policy, nodeAttrs funnel)"
    for k in caps:
        if k.startswith("https://tailscale.com/cap/funnel-ports"):
            portas = urllib.parse.parse_qs(urllib.parse.urlparse(k).query).get("ports", [""])[0]
            for faixa in portas.split(","):
                a, _, b = faixa.partition("-")
                if a.isdigit() and int(a) <= int(p) <= int(b or a): return None
            return f"port {p} is not among the Funnel ports allowed ({portas})"
    return "the tailnet did not report the allowed Funnel ports"

class Inconclusive(Exception): pass

def dns_publico(h):
    ips = []
    for url in (f"https://dns.google/resolve?name={h}&type=A", f"https://cloudflare-dns.com/dns-query?name={h}&type=A"):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
            r = json.load(urllib.request.urlopen(req, timeout=5))
        except (OSError, ValueError):
            continue
        ips = [x["data"] for x in r.get("Answer") or [] if x.get("type") == 1]
        break
    else:
        raise Inconclusive("no public DNS answered (DoH)")
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    ips = [i for i in ips if ipaddress.ip_address(i).is_global and ipaddress.ip_address(i) not in cgnat]
    return ips

def nomes_loopback():
    n = {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback", ""}
    try:
        for l in open("/etc/hosts"):
            f = l.split("#", 1)[0].split()
            if len(f) > 1 and eh_ip_local(f[0]): n.update(x.lower().rstrip(".") for x in f[1:])
    except OSError:
        pass
    return n

def eh_ip_local(h):
    h = h.strip("[]").split("%", 1)[0]
    try: ip = ipaddress.ip_address(h)
    except ValueError:
        # legacy IPv4 forms the resolver accepts: 127.1, 2130706433, 0x7f.1, 0177.0.0.1
        if not re.match(r"^[0-9a-fA-FxX.]+$", h): return False
        try: ip = ipaddress.ip_address(socket.inet_aton(h))
        except OSError: return False
    if getattr(ip, "ipv4_mapped", None): ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified

ALVO_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9+.-]*://)?(?:[^@/\s]*@)?(\[[^\]]*\]|[^/:\s\[\]]*):(\d{1,5})(?:[/?#].*)?$")

def aponta_para(v, porta_alvo, chave, locais):
    v = v.strip()
    if chave in ("Proxy", "TCPForward") and v.isdigit(): return int(v) == porta_alvo
    m = ALVO_RE.match(v)
    if not m or int(m.group(2)) != porta_alvo: return False
    h = m.group(1).strip("[]").lower().rstrip(".")
    return h in locais or eh_ip_local(h) or resolve_local(h)

_resolvidos = {}
def resolve_local(h):
    """a name that resolves (DNS, /etc/hosts, mDNS...) to loopback counts as loopback; no answer in 3 s does not count"""
    if not h or h in _resolvidos: return _resolvidos.get(h, False)
    import threading
    res = []
    def f():
        try: res.extend(i[4][0] for i in socket.getaddrinfo(h, None))
        except OSError: pass
    t = threading.Thread(target=f, daemon=True); t.start(); t.join(3)
    _resolvidos[h] = any(eh_ip_local(x) for x in res)
    return _resolvidos[h]

def achados(no, porta_alvo, meu_cam, locais, onde="", chave=""):
    if isinstance(no, dict):
        for k, v in no.items():
            if chave == "Handlers" and meu_cam is not None and k == meu_cam: continue   # our own handler
            yield from achados(v, porta_alvo, meu_cam, locais, f"{onde}/{k}" if chave != "Handlers" else f"{onde}/<path>", k)
    elif isinstance(no, list):
        for v in no: yield from achados(v, porta_alvo, meu_cam, locais, onde, chave)
    elif isinstance(no, str) and aponta_para(no, porta_alvo, chave, locais):
        yield onde

def nos_serve(cfg):
    """the top ServeConfig and the nested ones (Foreground per session, Services per service)"""
    if not isinstance(cfg, dict): return
    yield cfg
    for grupo in ("Foreground", "Services"):
        for sub in (cfg.get(grupo) or {}).values():
            yield from nos_serve(sub)

def tem_caminho(cfg, c):
    return any(c in ((w or {}).get("Handlers") or {}) for n in nos_serve(cfg) for w in (n.get("Web") or {}).values())

def handlers(cfg):
    for hp, web in (cfg.get("Web") or {}).items():
        for cam, h in ((web or {}).get("Handlers") or {}).items():
            yield hp, cam, (h or {})

TEST_TIME = 80   # s of retries in ws-test and https-test

def conecta(h, p):
    """TLS to the public address of h, never the tailnet one"""
    ips = dns_publico(h)
    if not ips: raise Inconclusive("the name does not exist in public DNS yet")
    try:
        s = ssl.create_default_context().wrap_socket(socket.create_connection((ips[0], int(p)), timeout=8), server_hostname=h)
    except OSError as e:
        raise Inconclusive(f"connection to the public address failed ({type(e).__name__})")
    s.settimeout(8); return s

def tenta_ws(h, p, c):
    try:
        s = conecta(h, p)
        s.sendall((f"GET {c} HTTP/1.1\r\nHost: {h}:{p}\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
                   "Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                   "Sec-WebSocket-Protocol: binary\r\n\r\n").encode())
        linha = s.recv(200).split(b"\r\n", 1)[0].decode(errors="replace"); s.close()
    except OSError as e:
        raise Inconclusive(f"connection to the public address failed ({type(e).__name__})")
    m = re.match(r"^HTTP/1\.[01] (\d{3})", linha)
    return m.group(1) if m else "000"

def tenta_https(h, p, c):
    k = http.client.HTTPConnection(h, int(p)); k.sock = conecta(h, p)
    sid = {"X-Funnelate-Session": secrets.token_urlsafe(32)}
    def post(what, **extra):
        k.request("POST", f"{c}/{what}", body=b"", headers={**sid, **extra})
        r = k.getresponse(); d = r.read()
        return r.status if r.status != 200 or r.getheader("X-Funnelate") else "200 from something else", d
    try:
        st, _ = post("open")
        if st != 200: return str(st)
        k.sock.settimeout(25)   # the bridge holds /down for up to 20 s
        st, d = post("down", **{"X-Funnelate-Offset": "0"})
        post("close")
        return str(st) if st != 200 else "ssh" if d.startswith(b"SSH-2.0-") else "no ssh banner"
    except (OSError, http.client.HTTPException) as e:
        raise Inconclusive(f"connection to the public address failed ({type(e).__name__})")
    finally:
        k.close()

def insiste(tentativa, certo):
    """retries until the answer is the right one; prints the last answer and returns the exit code"""
    import time
    fim = time.monotonic() + TEST_TIME; espera = min(5, TEST_TIME); ultimo = None
    while True:
        try: ultimo = tentativa()
        except Inconclusive as e: ultimo = e
        if ultimo == certo: print(certo); return 0
        if time.monotonic() + espera > fim: break
        time.sleep(espera); espera = min(espera * 2, 20)
    if isinstance(ultimo, Inconclusive): print(f"inconclusive: {ultimo}"); return 3
    print(ultimo); return 1

def main(a):
    if len(a) < 2: fail(__doc__)
    cmd = a[1]
    if cmd == "new-path" and len(a) == 3:
        c = "/h" + "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789") for _ in range(40))
        try: fd = os.open(a[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError: fail(f"{a[2]} already exists")
        os.write(fd, (c + "\n").encode()); os.close(fd); return 0
    if cmd == "funnel-allowed" and len(a) == 3:
        m = pode_funnel(porta(a[2]))
        if m: print("Funnel unavailable: " + m + ". Enable Funnel for this node in the tailnet admin console (HTTPS and the funnel attribute in the policy) and run again.", file=sys.stderr); return 1
        return 0
    if cmd == "port-free" and len(a) == 3:
        cfg, _ = config(); return 1 if porta_usada(cfg, porta(a[2])) else 0
    if cmd == "port-shareable" and len(a) == 3:
        cfg, _ = config(); p = porta(a[2]); m = nao_compartilha(cfg, f"{host()}:{p}", p)
        if m: print("tsfunnel: " + m, file=sys.stderr); return 1
        return 0
    if cmd == "publish" and (len(a) == 5 or (len(a) == 6 and a[5] == "shared")):
        p, c, alvo = porta(a[2]), ler_caminho(a[3]), a[4]
        if not re.match(r"^http://127\.0\.0\.1:[1-9][0-9]{3,4}$", alvo): fail("target must be http://127.0.0.1:PORT")
        cfg, etag = config()
        hp = f"{host()}:{p}"; outros = None
        if len(a) == 6:
            m = nao_compartilha(cfg, hp, p)
            if m: fail(m, 1)
            if porta_usada(cfg, p): outros = json.dumps(cfg, sort_keys=True)
        elif porta_usada(cfg, p): fail(f"port {p} already used in serve/funnel", 1)
        m = pode_funnel(p)
        if m: fail("Funnel unavailable: " + m, 1)
        if outros:
            if c in cfg["Web"][hp]["Handlers"]: fail("this path is already published", 1)
            cfg["Web"][hp]["Handlers"][c] = {"Proxy": alvo}
        else:   # "or {}": the API may write an empty section as null
            for k, kk, v in (("TCP", p, {"HTTPS": True}), ("Web", hp, {"Handlers": {c: {"Proxy": alvo}}}), ("AllowFunnel", hp, True)):
                cfg[k] = {**(cfg.get(k) or {}), kk: v}
        salvar(cfg, etag)
        cfg, _ = config()
        ok = any(h2 == hp and c2 == c and h.get("Proxy") == alvo for h2, c2, h in handlers(cfg)) and (cfg.get("AllowFunnel") or {}).get(hp)
        if ok and outros:   # everything that was there is still there, unchanged
            cfg["Web"][hp]["Handlers"].pop(c)
            ok = json.dumps(cfg, sort_keys=True) == outros
        return 0 if ok else fail("published, but it does not show up as expected", 1)
    if cmd == "remove" and len(a) == 4:
        p, c = porta(a[2]), ler_caminho(a[3])
        cfg, etag = config(); mudou = False
        for n in nos_serve(cfg):
            for hp in list((n.get("Web") or {})):
                web = n["Web"][hp] or {}
                if c not in (web.get("Handlers") or {}): continue
                del web["Handlers"][c]; mudou = True
                if web["Handlers"] or set(web) - {"Handlers"}: continue   # something else is left on this host: keep it
                del n["Web"][hp]
                (n.get("AllowFunnel") or {}).pop(hp, None)
                pp = hp.rsplit(":", 1)[-1]
                # the port goes only if nothing else uses it and it is exactly what publish creates
                if not any(k.rsplit(":", 1)[-1] == pp for k in (n.get("Web") or {})) and (n.get("TCP") or {}).get(pp) == {"HTTPS": True}:
                    del n["TCP"][pp]
        if mudou: salvar(cfg, etag)
        cfg, _ = config()
        return 1 if tem_caminho(cfg, c) else 0
    if cmd == "check" and len(a) == 5:
        p, c, alvo = porta(a[2]), ler_caminho(a[3]), a[4]
        cfg, _ = config(); hp = f"{host()}:{p}"
        ok = any(h2 == hp and c2 == c and h.get("Proxy") == alvo for h2, c2, h in handlers(cfg)) and (cfg.get("AllowFunnel") or {}).get(hp)
        return 0 if ok else 1
    if cmd == "others-to" and len(a) in (3, 4):
        m = re.match(r"^(?:http://127\.0\.0\.1:)?([1-9][0-9]{0,4})$", a[2])
        if not m: fail("target: PORT or http://127.0.0.1:PORT")
        pa = int(m.group(1)); c = ler_caminho(a[3]) if len(a) == 4 and os.path.lexists(a[3]) else None
        cfg, _ = config()
        ach = list(achados(cfg, pa, c, nomes_loopback()))
        if ach:
            print(f"{len(ach)} unknown publication(s) pointing to port {pa} on loopback: " + ", ".join(ach), file=sys.stderr)
            return 1
        return 0
    if cmd in ("ws-test", "https-test") and len(a) == 4:
        p, c = porta(a[2]), ler_caminho(a[3]); h = host()
        if cmd == "ws-test": return insiste(lambda: tenta_ws(h, p, c), "101")
        return insiste(lambda: tenta_https(h, p, c), "ssh")
    fail(__doc__)

if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except FileNotFoundError as e:
        fail(f"not found: {e.filename or e}")
    except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
        fail(f"{type(e).__name__}: {e}")
