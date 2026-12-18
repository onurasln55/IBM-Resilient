import argparse
import configparser
import fcntl
import html
import json
import logging
import os
import smtplib
import sys
import time
from datetime import datetime
from email.message import EmailMessage

import requests
import urllib3

LOG = logging.getLogger("pb_monitor")


ERROR_KEY_HINTS = ("error", "exception", "traceback", "reason", "fail")

FAILED_ACTIVITY_STATUSES = {"failed", "error", "errored", "terminated"}


class SoarClient:
    def __init__(self, host, port, org_id, key_id, key_secret, verify):
        self.host = host
        self.base = f"https://{host}:{port}/rest/orgs/{org_id}"
        self.s = requests.Session()
        self.s.auth = (key_id, key_secret)
        self.s.verify = verify
        self.s.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Requested-With": "XMLHttpRequest",
        })

    def _req(self, method, uri, payload=None):
        r = self.s.request(method, self.base + uri, timeout=60,
                           data=json.dumps(payload) if payload is not None else None)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {uri} -> HTTP {r.status_code}: {r.text[:500]}")
        return r.json() if r.content else None

    def get(self, uri):
        return self._req("GET", uri)

    def post(self, uri, payload):
        return self._req("POST", uri, payload)


def now_ms():
    return int(time.time() * 1000)


def fmt_ms(ms):
    if not ms:
        return "-"
    return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")


def pick(d, *keys, default=None):
    for key in keys:
        cur, ok = d, True
        for part in key.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, "", [], {}):
            return cur
    return default


def collect_errors(obj, path="", out=None, depth=0):
    if out is None:
        out = []
    if depth > 8:
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if isinstance(v, str) and v.strip() and any(h in k.lower() for h in ERROR_KEY_HINTS):
                out.append((p, v.strip()))
            else:
                collect_errors(v, p, out, depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            collect_errors(v, f"{path}[{i}]", out, depth + 1)
    return out


def status_of(ex):
    st = ex.get("status") if isinstance(ex, dict) else None
    if isinstance(st, dict):
        st = pick(st, "name", "type", "value", "id", default="")
    return str(st or "").strip()


def query_executions(client, since_ms, page_size=500):
    uri = "/playbooks/execution/query_paged?include_activity_error_msg=true"
    start, results = 0, []
    while True:
        payload = {
            "filters": [{
                "logic_type": "all",
                "conditions": [
                    {"field_name": "start_time", "method": "gte", "value": since_ms},
                ],
            }],
            "sorts": [{"field_name": "start_time", "type": "asc"}],
            "start": start,
            "length": page_size,
        }
        resp = client.post(uri, payload) or {}
        data = resp.get("data", []) if isinstance(resp, dict) else resp
        results.extend(data)
        start += len(data)
        total = resp.get("recordsTotal", start) if isinstance(resp, dict) else start
        if not data or start >= total:
            break
    return results


def query_failed_executions(client, statuses, since_ms, limit=None):
    wanted = {s.lower() for s in statuses}
    failed = [ex for ex in query_executions(client, since_ms) if status_of(ex).lower() in wanted]
    return failed[:limit] if limit else failed


def get_activities(client, exec_id):
    try:
        resp = client.get(f"/playbooks/execution/{exec_id}/activities")
    except Exception as e:
        LOG.warning("Execution %s aktiviteleri alınamadı: %s", exec_id, e)
        return []
    if isinstance(resp, dict):
        resp = resp.get("data") or resp.get("activities") or [resp]
    return resp or []


def incident_is_active(client, inc_id):
    try:
        inc = client.get(f"/incidents/{inc_id}?handle_format=names")
        return inc.get("plan_status") in ("A", "Active")
    except Exception:
        return False


def describe_execution(ex):
    return {
        "exec_id": pick(ex, "id"),
        "playbook": pick(ex, "playbook_name", "playbook.display_name", "playbook.name",
                         default="(bilinmeyen playbook)"),
        "status": status_of(ex) or "?",
        "object_type": pick(ex, "object_type", "object.type_name", default="incident"),
        "object_id": pick(ex, "object_id", "object.id"),
        "incident_id": pick(ex, "incident_id", "object.incident_id", "object_id", "object.id"),
        "start_time": pick(ex, "start_time"),
        "last_activity_time": pick(ex, "last_activity_time", "end_time"),
    }


def build_error_lines(execution, activities):
    lines, seen = [], set()
    for act in activities:
        if not isinstance(act, dict):
            continue
        status = str(pick(act, "status", default="")).lower()
        errs = collect_errors(act)
        if not errs and status not in FAILED_ACTIVITY_STATUSES:
            continue
        name = pick(act, "name", "activity_name", "element_name", "component.name",
                    "type_name", "type", default="(isimsiz aktivite)")
        for field, msg in errs or [("status", status)]:
            if (name, msg) in seen:
                continue
            seen.add((name, msg))
            lines.append({"activity": str(name), "field": field, "message": msg})


    if not lines:
        for field, msg in collect_errors(execution):
            if ("-", msg) not in seen:
                seen.add(("-", msg))
                lines.append({"activity": "-", "field": field, "message": msg})
    if not lines:
        lines.append({"activity": "-", "field": "-",
                      "message": "SOAR API hata mesajı döndürmedi; incident'taki Playbook "
                                 "Progress ekranından kontrol edin."})
    return lines


def render_html(client, info, errors):
    e = html.escape
    inc_link = f"https://{client.host}/#incidents/{info['incident_id']}"
    rows = "".join(
        f"<tr><td>{e(x['activity'])}</td><td><code>{e(x['field'])}</code></td>"
        f"<td><pre>{e(x['message'][:4000])}</pre></td></tr>"
        for x in errors
    )
    return (
        f"<h3>Playbook hatası tespit edildi</h3>"
        f"<p><b>Playbook:</b> {e(str(info['playbook']))}<br>"
        f"<b>Execution ID:</b> {e(str(info['exec_id']))}<br>"
        f"<b>Durum:</b> {e(str(info['status']))}<br>"
        f"<b>Nesne:</b> {e(str(info['object_type']))} #{e(str(info['object_id']))}<br>"
        f"<b>Kaynak incident:</b> <a href='{e(inc_link)}'>#{e(str(info['incident_id']))}</a><br>"
        f"<b>Başlangıç:</b> {fmt_ms(info['start_time'])} &nbsp; "
        f"<b>Son aktivite:</b> {fmt_ms(info['last_activity_time'])}</p>"
        f"<h4>Hata nedeni</h4>"
        f"<table border='1' cellpadding='4'><tr><th>Aktivite</th><th>Alan</th><th>Mesaj</th></tr>"
        f"{rows}</table>"
    )


def create_monitor_incident(client, cfg, info, body_html):
    name = f"{cfg['name_prefix']} {info['playbook']} hata verdi"
    if cfg["group_by"] == "execution":
        name += f" (Incident #{info['incident_id']}, Exec #{info['exec_id']})"
    payload = {
        "name": name[:200],
        "description": {"format": "html", "content": body_html},
        "discovered_date": now_ms(),
        "plan_status": "A",
    }
    if cfg["severity"]:
        payload["severity_code"] = cfg["severity"]
    payload.update(cfg["extra_fields"])
    inc = client.post("/incidents?handle_format=names", payload)
    return inc["id"]


def _smtp_send(cfg, subject, body_html):
    em = cfg["email"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = em["from"]
    msg["To"] = ", ".join(em["to"])
    msg.set_content(f"{subject}\nDetay için HTML görünümü açın.")
    msg.add_alternative(f"<html><body>{body_html}</body></html>", subtype="html")

    cls = smtplib.SMTP_SSL if em["ssl"] else smtplib.SMTP
    with cls(em["host"], em["port"], timeout=30) as s:
        s.ehlo()
        if em["starttls"] and not em["ssl"]:
            s.starttls()
            s.ehlo()
        if em["user"]:
            if s.has_extn("auth"):
                s.login(em["user"], em["password"])
            else:
                LOG.warning("SMTP sunucusu AUTH desteklemiyor, kullanıcı adı/şifre olmadan gönderiliyor.")
        s.send_message(msg)


def send_email(cfg, info, body_html):
    subject = (f"{cfg['name_prefix']} '{info['playbook']}' playbook'u "
               f"#{info['incident_id']} numaralı incident'ta hata verdi")
    _smtp_send(cfg, subject, body_html)


def send_digest(client, cfg, items):
    e = html.escape
    max_rows = cfg["email"]["max_rows"]

    by_pb = {}
    for info, _ in items:
        by_pb[info["playbook"]] = by_pb.get(info["playbook"], 0) + 1
    summary = "".join(
        f"<tr><td>{e(str(pb))}</td><td align='right'>{n}</td></tr>"
        for pb, n in sorted(by_pb.items(), key=lambda x: -x[1])
    )

    rows = []
    for info, errors in items[:max_rows]:
        link = f"https://{client.host}/#incidents/{info['incident_id']}"
        msg = " | ".join(f"{x['activity']}: {x['message']}" if x["activity"] != "-" else x["message"]
                         for x in errors)
        rows.append(
            f"<tr><td>{e(str(info['playbook']))}</td>"
            f"<td><a href='{e(link)}'>#{e(str(info['incident_id']))}</a></td>"
            f"<td>{fmt_ms(info['start_time'])}</td>"
            f"<td>{e(str(info['exec_id']))}</td>"
            f"<td>{e(msg[:1000])}</td></tr>"
        )
    more = ""
    if len(items) > max_rows:
        more = (f"<p><i>Mailde ilk {max_rows} kayıt gösteriliyor, "
                f"{len(items) - max_rows} kayıt daha var. Tamamı için log dosyasına bakın.</i></p>")

    body = (
        f"<h3>{len(items)} yeni hatalı playbook çalıştırması</h3>"
        f"<h4>Playbook bazında özet</h4>"
        f"<table border='1' cellpadding='4' cellspacing='0'>"
        f"<tr><th>Playbook</th><th>Hata sayısı</th></tr>{summary}</table>"
        f"<h4>Detay</h4>"
        f"<table border='1' cellpadding='4' cellspacing='0'>"
        f"<tr><th>Playbook</th><th>Incident</th><th>Başlangıç</th><th>Exec ID</th><th>Hata</th></tr>"
        f"{''.join(rows)}</table>{more}"
    )
    subject = (f"{cfg['name_prefix']} {len(items)} playbook hatası "
               f"({len(by_pb)} farklı playbook)")
    _smtp_send(cfg, subject, body)


def add_note(client, inc_id, body_html):
    client.post(f"/incidents/{inc_id}/comments",
                {"text": {"format": "html", "content": body_html}})


def load_state(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    else:
        st = {}
    st.setdefault("processed", {})
    st.setdefault("open_by_playbook", {})
    st.setdefault("monitor_incidents", [])
    return st


def save_state(path, st, keep_ms):
    cutoff = now_ms() - keep_ms
    st["processed"] = {k: v for k, v in st["processed"].items() if v >= cutoff}
    st["monitor_incidents"] = st["monitor_incidents"][-5000:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def load_config(path):
    cp = configparser.ConfigParser()
    if not cp.read(path, encoding="utf-8"):
        sys.exit(f"Config okunamadı: {path}")
    s, m = cp["soar"], cp["monitor"]

    verify_raw = s.get("verify", "true").strip()
    verify = False if verify_raw.lower() == "false" else (True if verify_raw.lower() == "true" else verify_raw)

    extra_raw = m.get("extra_fields", "").strip()
    actions = {x.strip().lower() for x in m.get("action", "email").split(",") if x.strip()}
    email = None
    if "email" in actions:
        e = cp["email"]
        email = {
            "host": e["smtp_host"], "port": e.getint("smtp_port", 25),
            "ssl": e.getboolean("use_ssl", False), "starttls": e.getboolean("starttls", False),
            "user": e.get("username", "").strip(), "password": e.get("password", ""),
            "from": e["from"], "to": [x.strip() for x in e["to"].split(",") if x.strip()],
            "mode": e.get("email_mode", "digest").strip().lower(),
            "max_rows": e.getint("max_rows", 300),
        }
    return {
        "actions": actions,
        "email": email,
        "host": s["host"], "port": s.getint("port", 443), "org_id": s["org_id"],
        "api_key_id": s["api_key_id"], "api_key_secret": s["api_key_secret"],
        "verify": verify,
        "failed_statuses": [x.strip() for x in m.get("failed_statuses", "error,failed").split(",") if x.strip()],
        "lookback_minutes": m.getint("lookback_minutes", 60),
        "group_by": m.get("group_by", "playbook").strip().lower(),
        "name_prefix": m.get("name_prefix", "[PB-ERROR]"),
        "severity": m.get("severity", "").strip(),
        "add_note_to_source": m.getboolean("add_note_to_source", True),
        "exclude_playbooks": {x.strip() for x in m.get("exclude_playbooks", "").split(",") if x.strip()},
        "exclude_keywords": [x.strip().casefold() for x in m.get("exclude_keywords", "test").split(",") if x.strip()],
        "state_file": m.get("state_file", "/var/lib/pb_monitor/state.json"),
        "log_file": m.get("log_file", "").strip(),
        "extra_fields": json.loads(extra_raw) if extra_raw else {},
    }


def run(client, cfg, dry_run=False):
    state = load_state(cfg["state_file"])
    since = now_ms() - cfg["lookback_minutes"] * 60 * 1000
    executions = query_failed_executions(client, cfg["failed_statuses"], since)
    LOG.info("Son %s dk içinde %d hatalı playbook çalıştırması bulundu.",
             cfg["lookback_minutes"], len(executions))

    created = noted = skipped = mailed = 0
    digest = "email" in cfg["actions"] and cfg["email"]["mode"] == "digest"
    digest_items, digest_keys = [], []
    for ex in executions:
        info = describe_execution(ex)
        key = str(info["exec_id"])

        if key in state["processed"]:
            skipped += 1
            continue
        if info["playbook"] in cfg["exclude_playbooks"]:
            LOG.info("Exec %s atlandı (exclude listesinde: %s)", key, info["playbook"])
            state["processed"][key] = now_ms()
            continue
        pb_lower = str(info["playbook"]).casefold()
        hit = next((k for k in cfg["exclude_keywords"] if k in pb_lower), None)
        if hit:
            LOG.info("Exec %s atlandı (playbook adında '%s' geçiyor: %s)", key, hit, info["playbook"])
            state["processed"][key] = now_ms()
            continue
        if info["incident_id"] in state["monitor_incidents"]:
            LOG.info("Exec %s atlandı (monitor incident #%s üzerinde)", key, info["incident_id"])
            state["processed"][key] = now_ms()
            continue

        errors = build_error_lines(ex, get_activities(client, info["exec_id"]))
        body = render_html(client, info, errors)
        LOG.info("Exec %s | %s | incident #%s | %s", key, info["playbook"],
                 info["incident_id"], errors[0]["message"][:200])

        if dry_run:
            continue

        try:
            if "email" in cfg["actions"]:
                if digest:
                    digest_items.append((info, errors))
                    digest_keys.append(key)
                else:
                    send_email(cfg, info, body)
                    mailed += 1
                    LOG.info("  -> Mail gönderildi: %s", ", ".join(cfg["email"]["to"]))

            if "incident" not in cfg["actions"]:
                if not digest:
                    state["processed"][key] = now_ms()
                continue

            target = state["open_by_playbook"].get(info["playbook"]) if cfg["group_by"] == "playbook" else None
            if target and incident_is_active(client, target):
                add_note(client, target, body)
                noted += 1
                LOG.info("  -> Mevcut monitor incident #%s'e not eklendi", target)
            else:
                new_id = create_monitor_incident(client, cfg, info, body)
                state["monitor_incidents"].append(new_id)
                if cfg["group_by"] == "playbook":
                    state["open_by_playbook"][info["playbook"]] = new_id
                created += 1
                LOG.info("  -> Yeni monitor incident açıldı: #%s", new_id)

            if cfg["add_note_to_source"] and info["incident_id"]:
                try:
                    add_note(client, info["incident_id"],
                             f"<p><b>{html.escape(str(info['playbook']))}</b> playbook'u hata verdi. "
                             f"Detay için monitor incident'a bakın.</p>{body}")
                except Exception as e:
                    LOG.warning("  Kaynak incident'a not eklenemedi: %s", e)

            state["processed"][key] = now_ms()
        except Exception as e:

            LOG.error("  Exec %s işlenemedi: %s", key, e)

    if digest and digest_items and not dry_run:
        try:
            send_digest(client, cfg, digest_items)
            mailed = 1
            LOG.info("  -> %d hata tek mailde gönderildi: %s", len(digest_items),
                     ", ".join(cfg["email"]["to"]))
            for k in digest_keys:
                state["processed"][k] = now_ms()
        except Exception as e:

            LOG.error("Toplu mail gönderilemedi: %s", e)

    if not dry_run:
        save_state(cfg["state_file"], state, keep_ms=cfg["lookback_minutes"] * 60 * 1000 * 3)
    LOG.info("Bitti. mail=%d, yeni incident=%d, not=%d, daha önce işlenmiş=%d",
             mailed, created, noted, skipped)


def list_statuses(client, cfg):
    since = now_ms() - cfg["lookback_minutes"] * 60 * 1000
    exs = query_executions(client, since)
    counts = {}
    for ex in exs:
        counts[status_of(ex) or "(boş)"] = counts.get(status_of(ex) or "(boş)", 0) + 1
    print(f"Son {cfg['lookback_minutes']} dk içinde toplam {len(exs)} playbook çalıştırması:")
    for st, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {st:<20} {n}")


def dump(client, cfg):
    since = now_ms() - cfg["lookback_minutes"] * 60 * 1000
    exs = query_failed_executions(client, cfg["failed_statuses"], since, limit=1)
    if not exs:
        print(f"Son {cfg['lookback_minutes']} dk içinde status={cfg['failed_statuses']} çalıştırma yok.")
        print("Bu aralıktaki status dağılımı (failed_statuses'a doğru değeri yazın):")
        list_statuses(client, cfg)
        return
    ex = exs[0]
    print("=== EXECUTION ===")
    print(json.dumps(ex, indent=2, ensure_ascii=False))
    print("\n=== ACTIVITIES ===")
    print(json.dumps(get_activities(client, ex.get("id")), indent=2, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="IBM SOAR hatalı playbook monitörü")
    ap.add_argument("-c", "--config", default="pb_monitor.ini")
    ap.add_argument("--dry-run", action="store_true", help="Incident açmadan sadece logla")
    ap.add_argument("--dump", action="store_true", help="Bir hatalı execution'ın ham JSON'unu bas")
    ap.add_argument("--list-statuses", action="store_true",
                    help="Zaman aralığındaki çalıştırmaların status dağılımını göster")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    cfg = load_config(args.config)
    handlers = [logging.StreamHandler()]
    if cfg["log_file"]:
        handlers.append(logging.FileHandler(cfg["log_file"], encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    if cfg["verify"] is False:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    client = SoarClient(cfg["host"], cfg["port"], cfg["org_id"],
                        cfg["api_key_id"], cfg["api_key_secret"], cfg["verify"])
    if args.list_statuses:
        list_statuses(client, cfg)
        return
    if args.dump:
        dump(client, cfg)
        return


    os.makedirs(os.path.dirname(os.path.abspath(cfg["state_file"])), exist_ok=True)
    lock = open(cfg["state_file"] + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        LOG.warning("Başka bir instance çalışıyor, çıkılıyor.")
        return
    run(client, cfg, dry_run=args.dry_run)


if __name__ == "__main__":
    main() 
