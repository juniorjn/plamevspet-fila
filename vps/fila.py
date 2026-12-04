#!/usr/bin/env python3
"""
Publicador da fila do Instagram @plamevspet.

Roda na VPS a cada 2 minutos (systemd timer). A cada rodada:
  1. atualiza o repositório da fila (git pull);
  2. baixa as mídias dos posts novos para a pasta servida pelo Caddy;
  3. publica, pela API oficial do Instagram, os posts cujo horário chegou;
  4. grava o resultado em status/ e envia de volta para o GitHub;
  5. manda alerta no celular (ntfy) quando algo falha.

Comandos:
  fila.py tick           rodada normal (usada pelo timer)
  fila.py saude          confere token, conta e repositório (timer diário)
  fila.py status         mostra a fila e o estado de cada post
  fila.py testar-alerta  manda um alerta de teste para o celular

Só usa a biblioteca padrão do Python 3.
"""

import datetime as dt
import fcntl
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Sao_Paulo")

REPO_URL = os.environ.get("REPO_URL", "")
REPO_DIR = pathlib.Path(os.environ.get("REPO_DIR", "/opt/fila/repo"))
MEDIA_DIR = pathlib.Path(os.environ.get("MEDIA_DIR", "/srv/fila/media"))
STATE_FILE = pathlib.Path(os.environ.get("STATE_FILE", "/var/lib/fila/estado.json"))
LOCK_FILE = pathlib.Path(os.environ.get("LOCK_FILE", "/var/lib/fila/fila.lock"))
MEDIA_BASE_URL = os.environ.get("MEDIA_BASE_URL", "").rstrip("/")
IG_USER_ID = os.environ.get("IG_USER_ID", "")
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "")
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v25.0")
GRAPH_BASE = os.environ.get("GRAPH_BASE", f"https://graph.facebook.com/{GRAPH_VERSION}")
NTFY_URL = os.environ.get("NTFY_URL", "https://ntfy.sh")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
MAX_LATE_H = float(os.environ.get("ATRASO_MAXIMO_HORAS", "6"))
MAX_ATTEMPTS = int(os.environ.get("TENTATIVAS_MAXIMAS", "3"))
POLL_SECONDS = int(os.environ.get("INTERVALO_STATUS_SEGUNDOS", "10"))
POLL_LIMIT_SECONDS = int(os.environ.get("LIMITE_STATUS_SEGUNDOS", "900"))
GIT_ENABLED = os.environ.get("GIT_ATIVO", "1") == "1"

QUEUE_SUBDIR = "fila"
STATUS_SUBDIR = "status"
VIDEO_EXT = {".mp4", ".mov"}
TYPES = {"image", "carousel", "reels", "story"}


# ---------------------------------------------------------------- utilidades

def now():
    return dt.datetime.now(TZ)


def log(msg):
    print(f"[{now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def alert(title, msg, priority="high"):
    """Alerta no celular pelo ntfy. Nunca derruba a rodada se falhar."""
    log(f"ALERTA: {title} - {msg}")
    if not NTFY_TOPIC:
        return
    try:
        req = urllib.request.Request(
            f"{NTFY_URL}/{NTFY_TOPIC}",
            data=msg.encode("utf-8"),
            headers={"Title": title.encode("utf-8"), "Priority": priority, "Tags": "dog"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # noqa: BLE001
        log(f"falha ao enviar alerta: {e}")


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text("utf-8"))
    return {"posts": {}, "ultimo_pull_ok": None, "alertas_enviados": {}}


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE_FILE)


def alert_once(state, key, title, msg):
    """Evita repetir o mesmo alerta a cada rodada."""
    sent = state.setdefault("alertas_enviados", {})
    if key in sent:
        return
    sent[key] = now().isoformat()
    alert(title, msg)


# ---------------------------------------------------------------- git

def git(*args, check=True):
    return subprocess.run(["git", "-C", str(REPO_DIR), *args],
                          capture_output=True, text=True, check=check)


def git_sync(state):
    if not GIT_ENABLED:
        return True
    try:
        if not (REPO_DIR / ".git").exists():
            if not REPO_URL:
                raise RuntimeError("REPO_URL não configurado")
            REPO_DIR.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", REPO_URL, str(REPO_DIR)],
                           capture_output=True, text=True, check=True)
            git("config", "user.name", "VPS publicador")
            git("config", "user.email", "publicador@vps.local")
        git("pull", "--rebase", "-q")
        state["ultimo_pull_ok"] = now().isoformat()
        return True
    except subprocess.CalledProcessError as e:
        log(f"git falhou: {e.stderr.strip()}")
        return False
    except Exception as e:  # noqa: BLE001
        log(f"git falhou: {e}")
        return False


def git_push_status(message):
    if not GIT_ENABLED:
        return
    try:
        git("add", STATUS_SUBDIR)
        if git("diff", "--cached", "--quiet", check=False).returncode == 0:
            return
        git("commit", "-q", "-m", message)
        for _ in range(3):
            if git("push", "-q", check=False).returncode == 0:
                return
            git("pull", "--rebase", "-q", check=False)
        log("não consegui enviar o status para o GitHub; tento na próxima rodada")
    except subprocess.CalledProcessError as e:
        log(f"git push falhou: {e.stderr.strip()}")


# ---------------------------------------------------------------- fila

def read_queue():
    """Lê todos os posts em fila/*.json. Retorna (posts válidos, erros)."""
    items, errors = [], []
    qdir = REPO_DIR / QUEUE_SUBDIR
    if not qdir.exists():
        return items, errors
    for path in sorted(qdir.glob("*.json")):
        try:
            item = json.loads(path.read_text("utf-8"))
            validate(item)
            item["_quando"] = dt.datetime.fromisoformat(item["publish_at"]).astimezone(TZ)
            items.append(item)
        except Exception as e:  # noqa: BLE001
            errors.append((path.name, str(e)))
    return items, errors


def validate(item):
    for key in ("id", "publish_at", "type", "media"):
        if key not in item:
            raise ValueError(f"campo obrigatório ausente: {key}")
    if item["type"] not in TYPES:
        raise ValueError(f"tipo inválido: {item['type']}")
    if not isinstance(item["media"], list) or not item["media"]:
        raise ValueError("media precisa ser uma lista com pelo menos 1 arquivo")
    if item["type"] == "carousel" and not 2 <= len(item["media"]) <= 20:
        raise ValueError("carrossel precisa de 2 a 20 mídias")
    if item["type"] in {"image", "reels", "story"} and len(item["media"]) != 1:
        raise ValueError(f"{item['type']} usa exatamente 1 mídia")
    for m in item["media"] + ([item["cover"]] if item.get("cover") else []):
        if "url" not in m or "file" not in m:
            raise ValueError("cada mídia precisa de url e file")
        if "/" in m["file"] or m["file"].startswith("."):
            raise ValueError(f"nome de arquivo inválido: {m['file']}")
    if item["type"] == "reels" and not is_video(item["media"][0]["file"]):
        raise ValueError("Reels precisa de um vídeo .mp4 ou .mov")
    dt.datetime.fromisoformat(item["publish_at"])


def is_video(name):
    return pathlib.Path(name).suffix.lower() in VIDEO_EXT


def post_state(state, item):
    st = state["posts"].setdefault(item["id"], {"status": "pendente", "tentativas": 0})
    st.setdefault("pasta", f"{item['id']}-{secrets.token_hex(6)}")
    return st


def download_media(item, st):
    """Baixa as mídias para a pasta pública. Os links do Canva expiram, então baixa cedo."""
    folder = MEDIA_DIR / st["pasta"]
    folder.mkdir(parents=True, exist_ok=True)
    medias = item["media"] + ([item["cover"]] if item.get("cover") else [])
    for m in medias:
        dest = folder / m["file"]
        if dest.exists() and dest.stat().st_size > 0:
            continue
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(m["url"], headers={"User-Agent": "fila-plamevspet/1.0"})
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 16):
                f.write(chunk)
        if tmp.stat().st_size == 0:
            tmp.unlink()
            raise RuntimeError(f"download vazio: {m['file']}")
        tmp.replace(dest)
        dest.chmod(0o644)
    folder.chmod(0o755)


def public_url(st, filename):
    return f"{MEDIA_BASE_URL}/{st['pasta']}/{urllib.parse.quote(filename)}"


# ---------------------------------------------------------------- API do Instagram

class ApiError(Exception):
    pass


def api(method, path, params=None):
    params = dict(params or {})
    params["access_token"] = ACCESS_TOKEN
    url = f"{GRAPH_BASE}/{path}"
    data = None
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            err = json.loads(body).get("error", {})
            msg = err.get("error_user_msg") or err.get("message") or body
        except ValueError:
            msg = body
        raise ApiError(f"HTTP {e.code}: {msg}") from None


def wait_container(cid):
    """Espera o contêiner ficar pronto (vídeos levam alguns minutos)."""
    deadline = time.time() + POLL_LIMIT_SECONDS
    while True:
        res = api("GET", cid, {"fields": "status_code,status"})
        code = res.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return code
        if code in ("ERROR", "EXPIRED"):
            raise ApiError(f"contêiner {cid} com status {code}: {res.get('status', '')}")
        if time.time() > deadline:
            raise ApiError(f"contêiner {cid} não ficou pronto em {POLL_LIMIT_SECONDS}s")
        time.sleep(POLL_SECONDS)


def media_param(st, filename):
    key = "video_url" if is_video(filename) else "image_url"
    return key, public_url(st, filename)


def create_container(item, st):
    t, caption = item["type"], item.get("caption", "")
    me = f"{IG_USER_ID}/media"
    if t == "image":
        key, url = media_param(st, item["media"][0]["file"])
        res = api("POST", me, {key: url, "caption": caption})
    elif t == "carousel":
        children = []
        for m in item["media"]:
            key, url = media_param(st, m["file"])
            p = {key: url, "is_carousel_item": "true"}
            if key == "video_url":
                p["media_type"] = "VIDEO"
            child = api("POST", me, p)["id"]
            wait_container(child)
            children.append(child)
        res = api("POST", me, {"media_type": "CAROUSEL", "children": ",".join(children),
                               "caption": caption})
    elif t == "reels":
        p = {"media_type": "REELS", "video_url": public_url(st, item["media"][0]["file"]),
             "caption": caption, "share_to_feed": "true"}
        if item.get("cover"):
            p["cover_url"] = public_url(st, item["cover"]["file"])
        res = api("POST", me, p)
    else:  # story
        key, url = media_param(st, item["media"][0]["file"])
        res = api("POST", me, {"media_type": "STORIES", key: url})
    cid = res["id"]
    wait_container(cid)
    return cid


def publish(item, st, state):
    # Se uma rodada anterior criou o contêiner e caiu no meio, confere antes de repetir.
    if st.get("container_id"):
        try:
            code = api("GET", st["container_id"], {"fields": "status_code"}).get("status_code")
            if code == "PUBLISHED":
                st.update(status="publicado", publicado_em=now().isoformat())
                return
        except ApiError:
            pass
        st.pop("container_id", None)
    cid = create_container(item, st)
    st["container_id"] = cid
    save_state(state)  # grava antes de publicar: evita post duplicado se cair aqui
    res = api("POST", f"{IG_USER_ID}/media_publish", {"creation_id": cid})
    st.update(status="publicado", media_id=res.get("id"), publicado_em=now().isoformat())
    st.pop("erro", None)


# ---------------------------------------------------------------- rodada

def write_status(state, items, events):
    sdir = REPO_DIR / STATUS_SUBDIR
    sdir.mkdir(parents=True, exist_ok=True)
    resumo = []
    for item in sorted(items, key=lambda i: i["_quando"]):
        st = state["posts"].get(item["id"], {})
        resumo.append({
            "id": item["id"], "tipo": item["type"], "agendado_para": item["publish_at"],
            "status": st.get("status", "pendente"), "media_id": st.get("media_id"),
            "publicado_em": st.get("publicado_em"), "erro": st.get("erro"),
        })
    (sdir / "estado.json").write_text(
        json.dumps({"atualizado_em": now().isoformat(), "posts": resumo},
                   ensure_ascii=False, indent=2), "utf-8")
    if events:
        with open(sdir / "registro.jsonl", "a", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")


def tick():
    state = load_state()
    pulled = git_sync(state)
    if not pulled:
        last = state.get("ultimo_pull_ok")
        if last and now() - dt.datetime.fromisoformat(last) > dt.timedelta(hours=6):
            alert_once(state, f"git-{last[:13]}", "Fila sem atualizar",
                       "A VPS não consegue baixar a fila do GitHub há mais de 6 horas.")
    items, errors = read_queue()
    for name, err in errors:
        alert_once(state, f"invalido-{name}", "Post com erro na fila", f"{name}: {err}")

    events, changed = [], False
    for item in sorted(items, key=lambda i: i["_quando"]):
        st = post_state(state, item)
        if st["status"] in ("publicado", "perdido", "falhou"):
            continue

        # 1. baixa as mídias assim que o post entra na fila
        if st["status"] == "pendente":
            try:
                download_media(item, st)
                st["status"] = "pronto"
                changed = True
                log(f"mídias baixadas: {item['id']}")
            except Exception as e:  # noqa: BLE001
                st["erro"] = f"download: {e}"
                if now() - item["_quando"] > dt.timedelta(hours=MAX_LATE_H):
                    st["status"] = "perdido"
                    events.append({"em": now().isoformat(), "id": item["id"], "evento": "perdido"})
                    alert(f"Post perdido: {item['id']}", f"A mídia nunca baixou: {e}")
                    changed = True
                elif now() >= item["_quando"] - dt.timedelta(hours=2):
                    alert_once(state, f"download-{item['id']}", "Mídia não baixou",
                               f"{item['id']} ({item['_quando']:%d/%m %H:%M}): {e}")
                continue

        # 2. publica quando chega a hora
        if now() < item["_quando"]:
            continue
        late = now() - item["_quando"]
        if late > dt.timedelta(hours=MAX_LATE_H):
            st.update(status="perdido", erro=f"passou {late} do horário sem publicar")
            events.append({"em": now().isoformat(), "id": item["id"], "evento": "perdido"})
            alert(f"Post perdido: {item['id']}",
                  f"Não saiu até {MAX_LATE_H:g}h depois do horário. Reagende pelo Claude.")
            changed = True
            continue
        try:
            st["tentativas"] += 1
            log(f"publicando {item['id']} (tentativa {st['tentativas']})")
            publish(item, st, state)
            events.append({"em": now().isoformat(), "id": item["id"], "evento": "publicado",
                           "media_id": st.get("media_id")})
            log(f"publicado: {item['id']} -> {st.get('media_id')}")
        except Exception as e:  # noqa: BLE001
            st["erro"] = str(e)
            log(f"erro ao publicar {item['id']}: {e}")
            events.append({"em": now().isoformat(), "id": item["id"], "evento": "erro",
                           "erro": str(e)})
            if st["tentativas"] >= MAX_ATTEMPTS:
                st["status"] = "falhou"
                alert(f"Falha ao publicar: {item['id']}",
                      f"{st['tentativas']} tentativas. Último erro: {e}")
        changed = True
        save_state(state)

    save_state(state)
    if pulled and (changed or events or not (REPO_DIR / STATUS_SUBDIR / "estado.json").exists()):
        write_status(state, items, events)
        git_push_status(f"status: {now():%d/%m %H:%M}")


def saude():
    state = load_state()
    problems = []
    if not ACCESS_TOKEN or not IG_USER_ID:
        problems.append("ACCESS_TOKEN ou IG_USER_ID vazio em /etc/fila/config.env")
    else:
        try:
            acc = api("GET", IG_USER_ID, {"fields": "username"})
            lim = api("GET", f"{IG_USER_ID}/content_publishing_limit",
                      {"fields": "quota_usage,config"})
            usage = (lim.get("data") or [{}])[0].get("quota_usage")
            log(f"conta OK: @{acc.get('username')} | posts pela API nas últimas 24h: {usage}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"API do Instagram: {e}")
    if not git_sync(state):
        problems.append("não consegui atualizar o repositório da fila no GitHub")
    if not MEDIA_BASE_URL:
        problems.append("MEDIA_BASE_URL vazio")
    items, _ = read_queue()
    upcoming = [i for i in items if now() <= i["_quando"] <= now() + dt.timedelta(days=2)]
    if not upcoming:
        problems.append("nenhum post agendado para as próximas 48 horas")
    save_state(state)
    if problems:
        alert("Publicador precisa de atenção", "\n".join(problems))
        return 1
    log(f"tudo certo; {len(upcoming)} posts nas próximas 48h")
    return 0


def status():
    state = load_state()
    items, errors = read_queue()
    for item in sorted(items, key=lambda i: i["_quando"]):
        st = state["posts"].get(item["id"], {})
        print(f"{item['_quando']:%d/%m %H:%M}  {item['type']:<8} {st.get('status', 'pendente'):<10} "
              f"{item['id']}  {st.get('erro', '') or ''}")
    for name, err in errors:
        print(f"INVÁLIDO {name}: {err}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("outra rodada ainda está em andamento; saindo")
            return 0
        if cmd == "tick":
            tick()
            return 0
        if cmd == "saude":
            return saude()
        if cmd == "status":
            status()
            return 0
        if cmd == "testar-alerta":
            alert("Teste do publicador", "Se você recebeu isto, os alertas estão funcionando.",
                  priority="default")
            return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
