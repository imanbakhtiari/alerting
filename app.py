from flask import Flask, request, render_template, redirect, url_for, jsonify
import os
import requests
import time
import json
import re

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NUMBERS_FILE = os.path.join(BASE_DIR, "numbers.txt")
TEMPLATE_FILE = os.path.join(BASE_DIR, "template.txt")

TEAMS = ["all", "devops", "cloud", "web", "noc", "managers", "rouzbeh"]

# Default template is editable in UI; we provide a helpful default:
DEFAULT_TEMPLATE = "{emoji} status: {status}\nsummary: {summary}"

# ---------------- UTILITIES ---------------- #

def ensure_numbers_file():
    """Create numbers.txt with all sections if missing."""
    if not os.path.exists(NUMBERS_FILE):
        with open(NUMBERS_FILE, "w") as f:
            for t in TEAMS:
                f.write(f"[{t}]\n\n")
            f.write("[providers]\n\n")
            f.write("[sms_provider]\n\n")  # legacy, optional
            f.write("[setting]\n")
            f.write("nodata=disable\n")
            f.write("executionerror=disable\n")

def status_parts(s: str):
    """
    Return (emoji, normalized_state) without any fixed label text.
    Example: ("🚨", "firing"), ("✅", "resolved"), ("", "unknown")
    """
    val = (s or "").strip().lower()
    firing_like   = {"firing", "alerting", "critical", "warning", "error"}
    resolved_like = {"resolved", "ok", "normal", "inactive"}

    if val in firing_like:
        return "🚨", val
    if val in resolved_like:
        return "✅", val
    return "", (val or "unknown")

def _detect_kind(url: str) -> str:
    return "webhook" if "/hooks/" in (url or "") else "sms"

def provider_applies_to_team(provider, team: str) -> bool:
    targets = provider.get("teams", ["*"])
    if isinstance(targets, str):
        targets = [targets]
    targets = [t.lower() for t in targets]
    return "*" in targets or team.lower() in targets

def split_providers_for_team(providers, team: str):
    webhooks, sms = [], []
    for p in providers:
        url = p.get("url")
        if not url:
            continue
        if not provider_applies_to_team(p, team):
            continue
        kind = p.get("kind", "auto")
        kind = _detect_kind(url) if kind == "auto" else kind
        (webhooks if kind == "webhook" else sms).append(p)
    return webhooks, sms

def load_numbers():
    """
    Read teams, providers, and settings from numbers.txt.
    Supports legacy [sms_provider] (applies to all teams) and new [providers] JSON lines.
    """
    ensure_numbers_file()
    with open(NUMBERS_FILE, "r") as f:
        content = f.read()

    teams = {t: [] for t in TEAMS}
    providers = []
    settings = {"send_nodata": False, "send_executionerror": False}

    current_section = None
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue

        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1].strip().lower()
            continue

        if current_section in TEAMS:
            parts = line.split("|", 1)
            number = parts[0].strip()
            if not number:
                continue
            desc = parts[1].strip() if len(parts) > 1 else ""
            teams[current_section].append({"number": number, "desc": desc})
            continue

        if current_section == "sms_provider":  # legacy
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    url = obj.get("url") or obj.get("URL") or obj.get("provider")
                    headers = obj.get("headers", {})
                    if url:
                        providers.append({"teams": ["*"], "kind": "auto", "url": url, "headers": headers})
                except Exception:
                    providers.append({"teams": ["*"], "kind": "auto", "url": line, "headers": {}})
            else:
                providers.append({"teams": ["*"], "kind": "auto", "url": line, "headers": {}})
            continue

        if current_section == "providers":
            try:
                obj = json.loads(line)
                obj["teams"] = obj.get("teams", ["*"])
                obj["kind"] = obj.get("kind", "auto")
                obj["url"] = obj.get("url") or obj.get("URL")
                obj["headers"] = obj.get("headers", {})
                if obj["url"]:
                    providers.append(obj)
            except Exception:
                providers.append({"teams": ["*"], "kind": "auto", "url": line, "headers": {}})
            continue

        if current_section == "setting":
            if "=" in line:
                k, v = [p.strip().lower() for p in line.split("=", 1)]
                if k == "nodata":
                    settings["send_nodata"] = (v == "enable")
                elif k in ("executionerror", "execution_error"):
                    settings["send_executionerror"] = (v == "enable")

    return teams, providers, settings

def save_numbers(teams, providers, settings):
    with open(NUMBERS_FILE, "w") as f:
        for t in TEAMS:
            f.write(f"[{t}]\n")
            for entry in teams[t]:
                desc = entry.get("desc", "")
                f.write(f"{entry['number']} | {desc}\n" if desc else f"{entry['number']}\n")
            f.write("\n")

        f.write("[providers]\n")
        for p in providers:
            line = {
                "teams": p.get("teams", ["*"]),
                "kind": p.get("kind", "auto"),
                "url": p.get("url"),
                "headers": p.get("headers", {}),
            }
            f.write(json.dumps(line, ensure_ascii=False) + "\n")

        f.write("\n[sms_provider]\n\n")  # legacy section kept for readability

        f.write("[setting]\n")
        f.write(f"nodata={'enable' if settings.get('send_nodata') else 'disable'}\n")
        f.write(f"executionerror={'enable' if settings.get('send_executionerror') else 'disable'}\n")

def get_template():
    if os.path.exists(TEMPLATE_FILE):
        with open(TEMPLATE_FILE, "r") as f:
            return f.read().strip()
    return None

def save_template(template):
    if not template:
        if os.path.exists(TEMPLATE_FILE):
            os.remove(TEMPLATE_FILE)
    else:
        with open(TEMPLATE_FILE, "w") as f:
            f.write(template)

def build_message(data, custom_template=None):
    """Build message text from Grafana/Alertmanager payload with flexible placeholders."""
    messages = []
    template = custom_template if custom_template else DEFAULT_TEMPLATE

    def fill(status, summary, description, alertname):
        emoji, status_norm = status_parts(status)
        # expose multiple placeholders for UI flexibility
        return template.format(
            emoji=emoji,
            status=status_norm,
            status_with_emoji=(f"{emoji} {status_norm}".strip()),
            summary=summary,
            description=description,
            alertname=alertname,
        )

    if "alerts" in data:  # Alertmanager array format
        for a in data["alerts"]:
            status = a.get("status", "firing")
            annotations = a.get("annotations", {})
            summary = annotations.get("summary", "No summary")
            description = annotations.get("description", "")
            alertname = a.get("labels", {}).get("alertname", "")
            messages.append(fill(status, summary, description, alertname))

    elif "title" in data and "state" in data:  # Grafana single-event
        status = data.get("state", "firing")
        summary = data.get("message", "No message")
        alertname = data.get("ruleName", "") or data.get("title", "")
        messages.append(fill(status, summary, "", alertname))

    return "\n".join(messages)

def send_sms(numbers, message, providers):
    """Send to providers (webhook or SMS)."""
    for provider in providers:
        try:
            url = provider.get("url") if isinstance(provider, dict) else str(provider)
            headers = provider.get("headers", {}) if isinstance(provider, dict) else {}
            if not url:
                continue

            if "/hooks/" in url:  # webhook
                payload = {"text": message}
                resp = requests.post(url, json=payload, headers=headers, timeout=10)
                print(f"[Webhook] sent via {mask_url(url)}: {resp.status_code} {resp.text}")
            else:  # SMS
                seen = set()
                for number in numbers:
                    if number in seen:
                        continue
                    seen.add(number)
                    payload = {"receptor": number, "message": message}
                    resp = requests.post(url, data=payload, headers=headers, timeout=10)
                    print(f"[SMS] to {number} via {mask_url(url)}: {resp.status_code} {resp.text}")

        except Exception as e:
            safe_url = provider.get("url") if isinstance(provider, dict) else provider
            print(f"❌ Failed to send via provider {mask_url(safe_url)}: {e}")

        time.sleep(1)

def is_muted_alertname(name: str, summary: str, settings: dict) -> bool:
    if not settings.get("send_nodata", False):
        if name == "DatasourceNoData" or "DatasourceNoData" in (summary or ""):
            return True
    if not settings.get("send_executionerror", False):
        if name == "DatasourceError" or "DatasourceError" in (summary or ""):
            return True
    return False

def filter_payload_for_sms(data: dict, settings: dict) -> dict:
    if "alerts" in data:
        filtered = []
        for a in data.get("alerts", []):
            name = a.get("labels", {}).get("alertname", "")
            summary = a.get("annotations", {}).get("summary", "")
            if not is_muted_alertname(name, summary, settings):
                filtered.append(a)
        return {"alerts": filtered}

    if "title" in data and "state" in data:
        name = data.get("ruleName", "") or data.get("title", "")
        summary = data.get("message", "")
        if is_muted_alertname(name, summary, settings):
            return {}
        return dict(data)

    return dict(data)

# ---------------- SECURITY ---------------- #

def mask_url(url: str) -> str:
    if not url:
        return url
    url = re.sub(r'(?i)(apikey|token|key|secret)=([^&]+)', r'\1=*****', url)
    url = re.sub(r'/[A-Za-z0-9]{20,}(?=/|$)', r'/*****', url)
    return url

def mask_headers(headers: dict) -> dict:
    safe = {}
    for k, v in headers.items():
        safe[k] = "*****" if ("authorization" in k.lower() or "token" in k.lower()) else v
    return safe

def mask_providers(providers):
    safe = []
    for p in providers:
        safe.append({
            "url": mask_url(p.get("url")),
            "headers": mask_headers(p.get("headers", {})),
            "kind": p.get("kind", "auto"),
            "teams": p.get("teams", ["*"]),
        })
    return safe

# ---------------- ROUTES ---------------- #

@app.route("/")
def index():
    teams, providers, settings = load_numbers()
    template = get_template()
    safe_providers = mask_providers(providers)
    return render_template(
        "index.html",
        teams=teams,
        providers=safe_providers,
        template=template,
        settings=settings,
        all_teams=TEAMS,
    )

@app.route("/add_number/<team>", methods=["POST"])
def add_number(team):
    number = request.form.get("number")
    desc = request.form.get("desc", "")
    teams, providers, settings = load_numbers()

    if team in teams and number:
        if not any(entry["number"] == number for entry in teams[team]):
            teams[team].append({"number": number, "desc": desc})
        if not any(entry["number"] == number for entry in teams["all"]):
            teams["all"].append({"number": number, "desc": desc})
        save_numbers(teams, providers, settings)

    return redirect(url_for("index"))

@app.route("/remove_number/<team>/<number>")
def remove_number(team, number):
    teams, providers, settings = load_numbers()
    if team in teams:
        teams[team] = [n for n in teams[team] if n["number"] != number]
        save_numbers(teams, providers, settings)
    return redirect(url_for("index"))

@app.route("/add_provider", methods=["POST"])
def add_provider():
    url = request.form.get("url")
    headers_raw = request.form.get("headers", "")
    kind = (request.form.get("kind") or "auto").lower()  # auto|sms|webhook
    teams_selected = request.form.getlist("teams")

    headers = {}
    if headers_raw:
        try:
            headers = json.loads(headers_raw)
        except Exception:
            pass

    if not teams_selected:
        teams_selected = ["*"]

    teams, providers, settings = load_numbers()
    prov = {"url": url, "headers": headers, "kind": kind, "teams": teams_selected}
    providers.append(prov)
    save_numbers(teams, providers, settings)
    return redirect(url_for("index"))

@app.route("/remove_provider/<int:idx>")
def remove_provider(idx):
    teams, providers, settings = load_numbers()
    if 0 <= idx < len(providers):
        providers.pop(idx)
        save_numbers(teams, providers, settings)
    return redirect(url_for("index"))

@app.route("/set_template", methods=["POST"])
def set_template():
    template = request.form.get("template")
    save_template(template)
    return redirect(url_for("index"))

@app.route("/set_settings", methods=["POST"])
def set_settings():
    teams, providers, settings = load_numbers()
    settings["send_nodata"] = bool(request.form.get("nodata"))
    settings["send_executionerror"] = bool(request.form.get("executionerror"))
    save_numbers(teams, providers, settings)
    return redirect(url_for("index"))

@app.route("/alert/<team>", methods=["POST"])
def alert(team):
    data = request.get_json(force=True)
    template = get_template()
    teams, providers, settings = load_numbers()

    # recipients
    entries = teams.get(team, [])
    seen = set()
    unique_numbers = []
    for entry in entries:
        number = entry["number"]
        if number not in seen:
            seen.add(number)
            unique_numbers.append(number)

    # providers for this team
    webhook_providers, sms_providers = split_providers_for_team(providers, team)

    # messages
    message_all = build_message(data, template)  # webhooks (unfiltered)
    data_sms = filter_payload_for_sms(data, settings)
    message_sms = build_message(data_sms, template) if data_sms and data_sms != {"alerts": []} else ""

    # send
    if message_all.strip() and webhook_providers:
        send_sms(unique_numbers, message_all, webhook_providers)

    sms_recipients = []
    if message_sms.strip() and sms_providers:
        send_sms(unique_numbers, message_sms, sms_providers)
        sms_recipients = unique_numbers[:]

    return jsonify({
        "status": "ok",
        "webhooks_sent": bool(message_all.strip() and webhook_providers),
        "sms_sent": bool(message_sms.strip() and sms_providers),
        "sms_recipients": sms_recipients,
    })

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)

