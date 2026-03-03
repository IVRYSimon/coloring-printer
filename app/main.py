"""
Coloring Page Printer - "MalDruck"
A self-hosted coloring page manager with random print functionality.
Designed for Home Assistant integration and kid-friendly smart buttons.
"""

import os
import re
import time
import json
import random
import socket
import hashlib
import logging
import subprocess
import asyncio
from pathlib import Path
from datetime import datetime, date
from typing import Optional
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Depends, Query, Request, File, UploadFile
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from fastapi.responses import JSONResponse, FileResponse, HTMLResponse
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

COLORING_DIR    = os.getenv("COLORING_DIR",    "/data/coloring-pages")
UPLOAD_DIR      = os.getenv("UPLOAD_DIR",      "/data/uploads")
THUMBNAIL_DIR   = os.getenv("THUMBNAIL_DIR",   "/app/static/thumbnails")
CONFIG_FILE     = os.getenv("CONFIG_FILE",     "/app/config/config.json")
API_TOKEN       = os.getenv("API_TOKEN",       "maldruck-secret-token")
DAILY_LIMIT     = int(os.getenv("DAILY_LIMIT", "10"))
DEFAULT_PRINTER = os.getenv("DEFAULT_PRINTER", "")
PRINTER_URI     = os.getenv("PRINTER_URI",     "")
LOG_LEVEL       = os.getenv("LOG_LEVEL",       "INFO")
HA_WEBHOOK_URL  = os.getenv("HA_WEBHOOK_URL",  "")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("maldruck")

# ---------------------------------------------------------------------------
# State / Database (JSON-file based, lightweight)
# ---------------------------------------------------------------------------

class AppState:
    def __init__(self):
        self.pages: list[dict] = []
        self.config: dict = {}
        self.print_history: list[dict] = []
        self.daily_counts: dict[str, int] = {}
        self.favorites: set[str] = set()
        self.hidden_ids: set[str] = set()
        self.page_names: dict[str, str] = {}   # custom display names keyed by page_id
        # Thumbnail generation progress (updated by background task)
        self.thumb_progress: dict = {"done": 0, "total": 0, "running": False}
        self._load_config()

    def _load_config(self):
        if Path(CONFIG_FILE).exists():
            try:
                with open(CONFIG_FILE, "r") as f:
                    data = json.load(f)
                self.config        = data.get("config", {})
                self.print_history = data.get("print_history", [])
                self.daily_counts  = data.get("daily_counts", {})
                self.favorites     = set(data.get("favorites", []))
                self.hidden_ids    = set(data.get("hidden_ids", []))
                self.page_names    = data.get("page_names", {})
                logger.info(
                    f"Config loaded: {len(self.favorites)} favorites, "
                    f"{len(self.hidden_ids)} hidden, "
                    f"{len(self.print_history)} history entries"
                )
            except Exception as e:
                logger.error(f"Failed to load config: {e} — using defaults")
                self.config = {"default_printer": DEFAULT_PRINTER, "daily_limit": DAILY_LIMIT}
                self._save()
        else:
            self.config = {"default_printer": DEFAULT_PRINTER, "daily_limit": DAILY_LIMIT}
            self._save()

    def _save(self):
        try:
            Path(CONFIG_FILE).parent.mkdir(parents=True, exist_ok=True)
            with open(CONFIG_FILE, "w") as f:
                json.dump({
                    "config":        self.config,
                    "print_history": self.print_history[-500:],
                    "daily_counts":  self.daily_counts,
                    "favorites":     list(self.favorites),
                    "hidden_ids":    list(self.hidden_ids),
                    "page_names":    self.page_names,
                }, f, indent=2, default=str)
        except Exception as e:
            logger.error(f"Failed to save config: {e}")

    def add_print(self, page_id: str, page_name: str, printer: str, job_id: str = ""):
        today = date.today().isoformat()
        self.print_history.append({
            "page_id":   page_id,
            "page_name": page_name,
            "printer":   printer,
            "job_id":    job_id,
            "timestamp": datetime.now().isoformat(),
        })
        self.daily_counts[today] = self.daily_counts.get(today, 0) + 1
        self._save()

    def prints_today(self) -> int:
        return self.daily_counts.get(date.today().isoformat(), 0)

    def get_daily_limit(self) -> int:
        return self.config.get("daily_limit", DAILY_LIMIT)

    def get_printed_ids(self) -> set:
        return {h["page_id"] for h in self.print_history}

    def set_favorite(self, page_id: str, value: bool):
        if value:
            self.favorites.add(page_id)
        else:
            self.favorites.discard(page_id)
        self._save()
        logger.info(f"Favorite {'added' if value else 'removed'}: {page_id}")


state = AppState()

# ---------------------------------------------------------------------------
# PDF Indexing & Thumbnail Generation
# ---------------------------------------------------------------------------

def generate_page_id(filepath: str) -> str:
    return hashlib.md5(filepath.encode()).hexdigest()[:12]


def get_category_from_path(filepath: str, base: str) -> str:
    rel = os.path.relpath(os.path.dirname(filepath), base)
    if rel == ".":
        return "Allgemein"
    return rel.replace(os.sep, " / ")


def _scan_dir(base: str, source: str, pages: list, hidden: set, names: dict):
    """
    Walk a directory and append found PDFs to `pages`.
    Applies NFS cache invalidation, hidden_ids filter, and custom page_names.
    """
    if not os.path.isdir(base):
        if source == "nfs":
            logger.error(f"Coloring directory not found or not accessible: {base}")
            logger.error("  → Check NFS mount: is /mnt/nfs/media/ausmalbilder mounted on the host?")
            logger.error("  → Check Docker volume in docker-compose.yml")
        return

    # Invalidate NFS directory listing cache before walking
    try:
        os.listdir(base)
    except Exception:
        pass

    try:
        for root, _dirs, files in os.walk(base):
            # Invalidate each subdirectory cache too
            try:
                os.listdir(root)
            except Exception:
                pass

            for f in sorted(files):
                if not f.lower().endswith(".pdf"):
                    continue
                filepath = os.path.join(root, f)
                page_id  = generate_page_id(filepath)

                if page_id in hidden:
                    continue

                # Custom name takes priority; fall back to filename-derived name
                name     = names.get(page_id) or \
                           Path(f).stem.replace("_", " ").replace("-", " ").title()
                category = get_category_from_path(filepath, base)

                pages.append({
                    "id":         page_id,
                    "name":       name,
                    "filename":   f,
                    "filepath":   filepath,
                    "category":   category,
                    "thumbnail":  f"/static/thumbnails/{page_id}.jpg",
                    "size_bytes": os.path.getsize(filepath),
                    "source":     source,
                })
    except Exception as e:
        logger.error(f"Error scanning {base}: {e}")


def scan_coloring_pages() -> list[dict]:
    pages = []
    _scan_dir(COLORING_DIR, "nfs",    pages, state.hidden_ids, state.page_names)
    _scan_dir(UPLOAD_DIR,   "upload", pages, state.hidden_ids, state.page_names)
    logger.info(
        f"Indexed {len(pages)} coloring pages "
        f"(nfs: {COLORING_DIR}, uploads: {UPLOAD_DIR})"
    )
    return pages


def generate_thumbnail(page: dict) -> bool:
    """Generate a JPEG thumbnail from the first page of a PDF using pdftoppm."""
    outpath = os.path.join(THUMBNAIL_DIR, f"{page['id']}.jpg")
    if os.path.exists(outpath):
        return True

    try:
        result = subprocess.run(
            [
                "pdftoppm", "-jpeg", "-f", "1", "-l", "1",
                "-scale-to", "400", "-singlefile",
                page["filepath"],
                outpath.replace(".jpg", ""),
            ],
            capture_output=True, timeout=15,
        )
        if result.returncode == 0:
            logger.debug(f"Thumbnail OK: {page['name']}")
            return True
        else:
            err = result.stderr.decode(errors="replace").strip()
            logger.warning(f"Thumbnail failed [{page['name']}]: {err}")
            return False
    except subprocess.TimeoutExpired:
        logger.warning(f"Thumbnail timeout [{page['name']}]")
        return False
    except FileNotFoundError:
        logger.error("pdftoppm not found — install poppler-utils in Dockerfile")
        return False
    except Exception as e:
        logger.warning(f"Thumbnail error [{page['name']}]: {e}")
        return False


async def generate_thumbnails_background(pages: list[dict]):
    """
    Generate missing thumbnails in the background without blocking startup.
    Progress tracked in state.thumb_progress / exposed via /api/thumbnail-progress.
    """
    Path(THUMBNAIL_DIR).mkdir(parents=True, exist_ok=True)
    missing = [
        p for p in pages
        if not os.path.exists(os.path.join(THUMBNAIL_DIR, f"{p['id']}.jpg"))
    ]

    if not missing:
        logger.info("All thumbnails already cached")
        state.thumb_progress = {"done": 0, "total": 0, "running": False}
        return

    logger.info(f"Background: generating {len(missing)}/{len(pages)} missing thumbnails")
    state.thumb_progress = {"done": 0, "total": len(missing), "running": True}

    loop = asyncio.get_event_loop()
    ok   = 0
    for p in missing:
        try:
            success = await loop.run_in_executor(None, generate_thumbnail, p)
            if success:
                ok += 1
        except Exception as e:
            logger.warning(f"Executor error for thumbnail [{p['name']}]: {e}")
        finally:
            state.thumb_progress["done"] += 1

    state.thumb_progress["running"] = False
    logger.info(f"Background thumbnail generation done: {ok}/{len(missing)} succeeded")


# ---------------------------------------------------------------------------
# Printer Discovery & Printing
# ---------------------------------------------------------------------------

def discover_printers() -> list[dict]:
    printers = []
    try:
        result = subprocess.run(
            ["lpstat", "-p", "-d"],
            capture_output=True, text=True, timeout=10,
        )
        current_default = ""
        for line in result.stdout.splitlines():
            if line.startswith("printer "):
                parts   = line.split()
                name    = parts[1]
                status  = "idle"     if "idle"     in line.lower() \
                     else "printing" if "printing" in line.lower() \
                     else "unknown"
                enabled = "disabled" not in line.lower()
                printers.append({
                    "name":       name,
                    "status":     status,
                    "enabled":    enabled,
                    "is_default": False,
                })
            elif "system default destination:" in line.lower():
                current_default = line.split(":")[-1].strip()

        for p in printers:
            if p["name"] == current_default:
                p["is_default"] = True

    except FileNotFoundError:
        logger.error("lpstat not found — CUPS not installed?")
    except subprocess.TimeoutExpired:
        logger.warning("lpstat timed out")
    except Exception as e:
        logger.error(f"Printer discovery (CUPS) failed: {e}")

    try:
        result = subprocess.run(
            ["avahi-browse", "-tpr", "_ipp._tcp"],
            capture_output=True, text=True, timeout=5,
        )
        cups_names = {p["name"] for p in printers}
        for line in result.stdout.splitlines():
            if line.startswith("=") and "IPv4" in line:
                parts = line.split(";")
                if len(parts) >= 8:
                    name = parts[3]
                    host = parts[6]
                    port = parts[8] if len(parts) > 8 else "631"
                    if name not in cups_names:
                        printers.append({
                            "name":       name,
                            "status":     "discovered",
                            "enabled":    True,
                            "is_default": False,
                            "uri":        f"ipp://{host}:{port}/ipp/print",
                        })
    except Exception:
        pass

    return printers


def get_default_printer() -> str:
    configured = state.config.get("default_printer", "")
    if configured:
        return configured
    try:
        result = subprocess.run(
            ["lpstat", "-d"], capture_output=True, text=True, timeout=5
        )
        for line in result.stdout.splitlines():
            if "system default destination:" in line.lower():
                return line.split(":")[-1].strip()
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Printer wake-up & job tracking
# ---------------------------------------------------------------------------

# In-memory job status store  {job_id: {"state": str, "job_id": str}}
job_statuses: dict[str, dict] = {}


def _extract_printer_ip(uri: str) -> str | None:
    """Parse host/IP from an ipp://host:port/path URI."""
    m = re.search(r"://([^/:]+)", uri)
    return m.group(1) if m else None


def _tcp_probe(host: str, port: int, timeout: float) -> bool:
    """Return True if a TCP connection to host:port succeeds within timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except Exception:
        return False


def _wake_printer_if_needed(printer_uri: str) -> float:
    """
    Probe the printer via TCP on ports 9100 (JetDirect) and 631 (IPP).
    The connection attempt itself wakes most HP printers from sleep.
    Returns the suggested warm-up wait in seconds (0 = already awake).
    """
    ip = _extract_printer_ip(printer_uri)
    if not ip:
        return 0.0
    for port in (9100, 631):
        if _tcp_probe(ip, port, timeout=2.5):
            logger.debug(f"Printer {ip}:{port} already awake")
            return 0.0
    # No response — printer is sleeping; the probes above sent the wake signal
    logger.info(f"Printer at {ip} appears asleep — wake signal sent, waiting for warm-up")
    return 20.0


def _get_job_state(job_id: str) -> str:
    """
    Query CUPS for the current state of a job.
    Returns: 'pending' | 'printing' | 'completed' | 'failed' | 'unknown'
    """
    printer_name = job_id.split("-")[0] if "-" in job_id else ""
    try:
        # Check the active queue
        cmd = ["lpstat", "-l", "-o", printer_name] if printer_name else ["lpstat", "-l"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if job_id in r.stdout:
            return "printing" if "processing" in r.stdout.lower() else "pending"
        # Check completed jobs
        r2 = subprocess.run(
            ["lpstat", "-W", "completed", "-l"],
            capture_output=True, text=True, timeout=5,
        )
        if job_id in r2.stdout:
            return "completed"
        # Not found anywhere — CUPS removes old entries; treat as done
        return "completed"
    except Exception as e:
        logger.warning(f"Job state check failed: {e}")
        return "unknown"


async def _track_job(job_id: str) -> None:
    """Background task: polls CUPS every 4 s until the job reaches a terminal state."""
    deadline = time.time() + 120
    while time.time() < deadline:
        await asyncio.sleep(4)
        loop = asyncio.get_running_loop()
        state_str = await loop.run_in_executor(None, _get_job_state, job_id)
        job_statuses[job_id]["state"] = state_str
        logger.debug(f"Job {job_id}: {state_str}")
        if state_str in ("completed", "failed"):
            return
    job_statuses[job_id]["state"] = "timeout"
    logger.warning(f"Job {job_id} tracking timed out after 120 s")


# ---------------------------------------------------------------------------
# Print
# ---------------------------------------------------------------------------

async def print_pdf(filepath: str, printer: str = "", copies: int = 1) -> dict:
    if not printer:
        printer = get_default_printer()
    if not printer:
        logger.warning("Print attempted but no printer configured")
        return {"success": False, "error": "Kein Drucker konfiguriert"}
    if not os.path.exists(filepath):
        logger.error(f"Print failed — PDF not found: {filepath}")
        return {"success": False, "error": "PDF nicht gefunden"}

    # --- Wake printer if sleeping ---
    loop = asyncio.get_running_loop()
    warmup = await loop.run_in_executor(None, _wake_printer_if_needed, PRINTER_URI)
    if warmup > 0:
        logger.info(f"Waiting {warmup:.0f} s for printer warm-up…")
        await asyncio.sleep(warmup)

    # --- Submit job, retry up to 3× on failure ---
    cmd = ["lp", "-d", printer, "-n", str(copies), "-o", "fit-to-page", "-o", "media=A4", filepath]
    last_err = ""
    for attempt in range(3):
        try:
            logger.info(f"Print attempt {attempt + 1}/3: {filepath} → {printer}")
            result = await loop.run_in_executor(
                None,
                lambda: subprocess.run(cmd, capture_output=True, text=True, timeout=30),
            )
            if result.returncode == 0:
                job_info = result.stdout.strip()
                job_id   = ""
                m = re.search(r"request id is (\S+)", job_info)
                if m:
                    job_id = m.group(1)
                logger.info(f"Print job accepted: {job_id or job_info}")
                if job_id:
                    job_statuses[job_id] = {"state": "pending", "job_id": job_id}
                    asyncio.create_task(_track_job(job_id))
                return {"success": True, "message": job_info, "printer": printer, "job_id": job_id}
            last_err = result.stderr.strip() or result.stdout.strip()
            logger.warning(f"Attempt {attempt + 1} failed (rc={result.returncode}): {last_err}")
        except subprocess.TimeoutExpired:
            last_err = "Timeout beim Senden des Druckauftrags"
            logger.warning(f"Attempt {attempt + 1} timed out")
        except Exception as e:
            last_err = str(e)
            logger.error(f"Attempt {attempt + 1} exception: {e}")
        if attempt < 2:
            await asyncio.sleep(5)

    logger.error(f"All 3 print attempts failed: {last_err}")
    return {"success": False, "error": last_err}


# ---------------------------------------------------------------------------
# Home Assistant Webhook
# ---------------------------------------------------------------------------

async def notify_ha_webhook(page: dict, prints_today: int, message_tts: str):
    if not HA_WEBHOOK_URL:
        return
    payload = {
        "page_id":      page["id"],
        "page_name":    page["name"],
        "category":     page["category"],
        "prints_today": prints_today,
        "message_tts":  message_tts,
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.post(HA_WEBHOOK_URL, json=payload)
            logger.info(f"HA webhook → {HA_WEBHOOK_URL} [{r.status_code}]")
    except httpx.TimeoutException:
        logger.warning(f"HA webhook timed out: {HA_WEBHOOK_URL}")
    except Exception as e:
        logger.warning(f"HA webhook failed (non-critical): {e}")


# ---------------------------------------------------------------------------
# Smart Random Selection
# ---------------------------------------------------------------------------

def pick_random_page(
    category: Optional[str] = None,
    favorites_only: bool = False,
) -> Optional[dict]:
    candidates = state.pages

    if favorites_only:
        candidates = [p for p in candidates if p["id"] in state.favorites]
        if not candidates:
            logger.info("No favorites found for random pick")
            return None

    if category and category != "all":
        candidates = [p for p in candidates if p["category"].lower() == category.lower()]

    if not candidates:
        return None

    printed_ids = state.get_printed_ids()
    unprinted   = [p for p in candidates if p["id"] not in printed_ids]

    if unprinted:
        page = random.choice(unprinted)
        logger.debug(f"Random pick (unprinted): {page['name']}")
        return page
    else:
        page = random.choice(candidates)
        logger.debug(f"Random pick (all printed, cycle reset): {page['name']}")
        return page


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

api_key_header = APIKeyHeader(name="X-API-Token", auto_error=False)


async def verify_token(api_key: str = Depends(api_key_header)) -> bool:
    return bool(api_key and api_key == API_TOKEN)


async def require_token(api_key: str = Depends(api_key_header)) -> bool:
    if not api_key or api_key != API_TOKEN:
        logger.warning(f"Unauthorized request (token={'set' if api_key else 'missing'})")
        raise HTTPException(status_code=401, detail="Ungültiger API-Token")
    return True


# ---------------------------------------------------------------------------
# Background Tasks
# ---------------------------------------------------------------------------

async def periodic_rescan():
    """
    Rescan coloring pages periodically.
    - Checks every 30 s for NFS reconnect → triggers immediate rescan
    - Full page rescan every 5 min (10 × 30 s)
    """
    nfs_was_up        = os.path.isdir(COLORING_DIR)
    cycles_to_rescan  = 10  # full rescan on 10th cycle = 5 min

    while True:
        await asyncio.sleep(30)
        try:
            nfs_now = os.path.isdir(COLORING_DIR)

            if not nfs_was_up and nfs_now:
                logger.info("NFS reconnect detected — immediate rescan triggered")
                nfs_was_up       = True
                cycles_to_rescan = 10
                state.pages      = scan_coloring_pages()
                asyncio.create_task(generate_thumbnails_background(state.pages))
                continue

            nfs_was_up        = nfs_now
            cycles_to_rescan -= 1

            if cycles_to_rescan <= 0:
                cycles_to_rescan = 10
                old_count   = len(state.pages)
                new_pages   = scan_coloring_pages()
                state.pages = new_pages
                if len(new_pages) != old_count:
                    logger.info(f"Rescan: page count {old_count} → {len(new_pages)}")
                asyncio.create_task(generate_thumbnails_background(new_pages))

        except Exception as e:
            logger.error(f"Periodic rescan error: {e}")


# ---------------------------------------------------------------------------
# App Lifecycle
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("MalDruck starting up...")
    logger.info(f"  Coloring dir : {COLORING_DIR}")
    logger.info(f"  Upload dir   : {UPLOAD_DIR}")
    logger.info(f"  Thumbnail dir: {THUMBNAIL_DIR}")
    logger.info(f"  Config file  : {CONFIG_FILE}")
    logger.info(f"  HA Webhook   : {HA_WEBHOOK_URL or '(not configured)'}")
    logger.info(f"  Daily limit  : {DAILY_LIMIT}")

    Path(UPLOAD_DIR).mkdir(parents=True, exist_ok=True)

    state.pages = scan_coloring_pages()

    if state.pages:
        cats = sorted(set(p["category"] for p in state.pages))
        logger.info(f"  Categories   : {cats}")

    thumb_task  = asyncio.create_task(generate_thumbnails_background(state.pages))
    rescan_task = asyncio.create_task(periodic_rescan())

    logger.info(f"Ready: {len(state.pages)} pages (thumbnails generating in background)")

    yield

    thumb_task.cancel()
    rescan_task.cancel()
    logger.info("MalDruck shut down")


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="MalDruck",
    description="Ausmalbilder-Drucker für die ganze Familie",
    version="3.0.0",
    lifespan=lifespan,
)

app.mount("/static", StaticFiles(directory="/app/static"), name="static")
templates = Jinja2Templates(directory="/app/templates")


# ---- PWA files (served at root path so SW has full scope) ----

@app.get("/manifest.json", include_in_schema=False)
async def pwa_manifest():
    return FileResponse("/app/static/manifest.json", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    return FileResponse(
        "/app/static/sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


# ---- Web UI ----

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    categories = sorted(set(p["category"] for p in state.pages))
    return templates.TemplateResponse("index.html", {
        "request":      request,
        "categories":   categories,
        "total_pages":  len(state.pages),
        "prints_today": state.prints_today(),
        "daily_limit":  state.get_daily_limit(),
    })


# ---- API: Pages ----

@app.get("/api/pages")
async def list_pages(
    category: Optional[str] = None,
    search:   Optional[str] = None,
    favorites_only: bool    = Query(False),
):
    pages = state.pages
    if favorites_only:
        pages = [p for p in pages if p["id"] in state.favorites]
    if category and category != "all":
        pages = [p for p in pages if p["category"].lower() == category.lower()]
    if search:
        s = search.lower()
        pages = [p for p in pages if s in p["name"].lower() or s in p["category"].lower()]

    result = [{**p, "favorited": p["id"] in state.favorites} for p in pages]
    return {"pages": result, "total": len(result)}


@app.get("/api/pages/{page_id}")
async def get_page(page_id: str):
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")
    return {**page, "favorited": page_id in state.favorites}


@app.get("/api/pages/{page_id}/preview")
async def preview_page(page_id: str):
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")
    thumb = os.path.join(THUMBNAIL_DIR, f"{page_id}.jpg")
    if os.path.exists(thumb):
        return FileResponse(thumb, media_type="image/jpeg")
    raise HTTPException(404, "Vorschau nicht verfügbar (noch nicht generiert)")


@app.get("/api/pages/{page_id}/pdf")
async def download_page(page_id: str):
    """PDF download (attachment — triggers browser save dialog)."""
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")
    return FileResponse(page["filepath"], media_type="application/pdf", filename=page["filename"])


@app.get("/api/pages/{page_id}/view")
async def view_page(page_id: str):
    """PDF inline view — Content-Disposition: inline so browsers display it, not download."""
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")
    return FileResponse(
        page["filepath"],
        media_type="application/pdf",
        headers={"Content-Disposition": f"inline; filename=\"{page['filename']}\""},
    )


@app.delete("/api/pages/{page_id}")
async def delete_page(page_id: str, auth: bool = Depends(require_token)):
    """
    Delete an uploaded PDF, or hide an NFS page (NFS mount is read-only).
    Hidden NFS pages can be un-hidden via /api/pages/{id}/unhide.
    """
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")

    if page.get("source") == "upload":
        try:
            os.remove(page["filepath"])
            thumb = Path(THUMBNAIL_DIR) / f"{page_id}.jpg"
            if thumb.exists():
                thumb.unlink()
            state.pages = [p for p in state.pages if p["id"] != page_id]
            state.favorites.discard(page_id)
            state._save()
            logger.info(f"Deleted uploaded file: {page['filepath']}")
            return {"success": True, "action": "deleted", "page_id": page_id}
        except Exception as e:
            logger.error(f"Delete failed: {e}")
            raise HTTPException(500, f"Löschen fehlgeschlagen: {e}")
    else:
        state.hidden_ids.add(page_id)
        state.favorites.discard(page_id)
        state._save()
        state.pages = [p for p in state.pages if p["id"] != page_id]
        logger.info(f"Hidden NFS page: {page_id} ({page['name']})")
        return {"success": True, "action": "hidden", "page_id": page_id}


@app.post("/api/pages/{page_id}/unhide")
async def unhide_page(page_id: str, auth: bool = Depends(require_token)):
    """Undo a hide — page will reappear on next rescan."""
    state.hidden_ids.discard(page_id)
    state._save()
    # Trigger immediate rescan so page reappears now
    state.pages = scan_coloring_pages()
    logger.info(f"Unhidden page: {page_id}")
    return {"success": True, "page_id": page_id, "total_pages": len(state.pages)}


@app.put("/api/pages/{page_id}/name")
async def rename_page(page_id: str, request: Request, auth: bool = Depends(require_token)):
    body     = await request.json()
    new_name = body.get("name", "").strip()
    if not new_name:
        raise HTTPException(400, "Name darf nicht leer sein")
    if len(new_name) > 200:
        raise HTTPException(400, "Name zu lang (max 200 Zeichen)")

    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")

    state.page_names[page_id] = new_name
    state._save()
    page["name"] = new_name   # update in-memory immediately
    logger.info(f"Renamed page {page_id}: {new_name}")
    return {"success": True, "page_id": page_id, "name": new_name}


@app.get("/api/categories")
async def list_categories():
    cats = {}
    for p in state.pages:
        c = p["category"]
        cats[c] = cats.get(c, 0) + 1
    return {"categories": [{"name": k, "count": v} for k, v in sorted(cats.items())]}


# ---- API: Upload ----

@app.post("/api/upload")
async def upload_pdf(file: UploadFile = File(...), auth: bool = Depends(require_token)):
    """Upload a PDF directly from the browser (drag & drop or file picker)."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Nur PDF-Dateien sind erlaubt")

    # Sanitise filename
    safe_name = re.sub(r'[^\w\s\-.]', '_', file.filename).strip("_. ")
    if not safe_name or safe_name.lower() == ".pdf":
        safe_name = f"upload_{int(time.time())}.pdf"
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"

    Path(UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    dest = Path(UPLOAD_DIR) / safe_name

    # Avoid overwriting existing files
    if dest.exists():
        stem = dest.stem
        dest = Path(UPLOAD_DIR) / f"{stem}_{int(time.time())}.pdf"

    try:
        content = await file.read()
        if not content:
            raise HTTPException(400, "Leere Datei")
        if len(content) > 50 * 1024 * 1024:
            raise HTTPException(400, "Datei zu groß (max 50 MB)")
        if content[:4] != b"%PDF":
            raise HTTPException(400, "Keine gültige PDF-Datei")

        dest.write_bytes(content)
        logger.info(f"Uploaded: {dest} ({len(content) // 1024} KB)")

        # Rescan and generate thumbnail immediately
        state.pages = scan_coloring_pages()
        new_page = next(
            (p for p in state.pages if p["filepath"] == str(dest)), None
        )
        if new_page:
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, generate_thumbnail, new_page)

        return {
            "success":  True,
            "filename": dest.name,
            "page":     {**new_page, "favorited": False} if new_page else None,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Upload failed: {e}")
        if dest.exists():
            dest.unlink()
        raise HTTPException(500, f"Upload fehlgeschlagen: {e}")


# ---- API: Favorites ----

@app.get("/api/favorites")
async def get_favorites():
    fav_pages = [
        {**p, "favorited": True}
        for p in state.pages if p["id"] in state.favorites
    ]
    return {"favorites": fav_pages, "total": len(fav_pages)}


@app.post("/api/favorites/{page_id}")
async def add_favorite(page_id: str, auth: bool = Depends(require_token)):
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")
    state.set_favorite(page_id, True)
    return {"favorited": True, "page_id": page_id, "page_name": page["name"]}


@app.delete("/api/favorites/{page_id}")
async def remove_favorite(page_id: str, auth: bool = Depends(require_token)):
    state.set_favorite(page_id, False)
    return {"favorited": False, "page_id": page_id}


# ---- API: Printing ----

@app.post("/api/print/random")
async def print_random(
    category:       Optional[str] = Query(None),
    printer:        Optional[str] = Query(None),
    favorites_only: bool          = Query(False),
    auth:           bool          = Depends(verify_token),
):
    limit = state.get_daily_limit()
    if limit > 0 and state.prints_today() >= limit:
        msg = f"Heute wurden schon {state.prints_today()} Bilder gedruckt. Das reicht für heute!"
        logger.info(f"Daily limit reached ({limit})")
        return JSONResponse(status_code=429, content={
            "success":      False,
            "error":        f"Tageslimit erreicht ({limit} Ausdrucke pro Tag)",
            "message_tts":  msg,
            "prints_today": state.prints_today(),
            "daily_limit":  limit,
        })

    page = pick_random_page(category, favorites_only=favorites_only)
    if not page:
        src = "Favoriten" if favorites_only else "Ausmalbilder"
        logger.warning(f"No pages for random (category={category}, fav={favorites_only})")
        return JSONResponse(status_code=404, content={
            "success":     False,
            "error":       f"Keine {src} gefunden",
            "message_tts": "Ich konnte leider kein Ausmalbild finden.",
        })

    result = await print_pdf(page["filepath"], printer or "")
    if result["success"]:
        state.add_print(page["id"], page["name"], result.get("printer", ""), result.get("job_id", ""))
        msg = f"Ich drucke dir jetzt: {page['name']}! Viel Spaß beim Ausmalen!"
        result["message_tts"] = msg
        asyncio.create_task(notify_ha_webhook(page, state.prints_today(), msg))
    else:
        result["message_tts"] = "Oh nein, der Drucker macht gerade nicht mit. Probier es gleich nochmal!"

    result["page"]         = {"id": page["id"], "name": page["name"], "category": page["category"]}
    result["prints_today"] = state.prints_today()
    result["daily_limit"]  = limit
    return result


@app.post("/api/print/{page_id}")
async def print_page(
    page_id: str,
    printer: Optional[str] = None,
    auth:    bool          = Depends(verify_token),
):
    page = next((p for p in state.pages if p["id"] == page_id), None)
    if not page:
        raise HTTPException(404, "Seite nicht gefunden")

    limit = state.get_daily_limit()
    if limit > 0 and state.prints_today() >= limit:
        return JSONResponse(status_code=429, content={
            "success":      False,
            "error":        f"Tageslimit erreicht ({limit} Ausdrucke pro Tag)",
            "prints_today": state.prints_today(),
            "daily_limit":  limit,
        })

    result = await print_pdf(page["filepath"], printer or "")
    if result["success"]:
        state.add_print(page["id"], page["name"], result.get("printer", ""), result.get("job_id", ""))
        msg = f"Ich drucke dir jetzt: {page['name']}! Viel Spaß beim Ausmalen!"
        asyncio.create_task(notify_ha_webhook(page, state.prints_today(), msg))

    result["page"]         = {"id": page["id"], "name": page["name"], "category": page["category"]}
    result["prints_today"] = state.prints_today()
    result["daily_limit"]  = limit
    return result


@app.post("/api/print/batch")
async def print_batch(request: Request, auth: bool = Depends(require_token)):
    body     = await request.json()
    page_ids = body.get("page_ids", [])
    printer  = body.get("printer", "")

    if not page_ids:
        raise HTTPException(400, "Keine Seiten angegeben")
    if len(page_ids) > 20:
        raise HTTPException(400, "Maximal 20 Seiten pro Batch")

    results = []
    success = 0
    limit   = state.get_daily_limit()

    for pid in page_ids:
        page = next((p for p in state.pages if p["id"] == pid), None)
        if not page:
            results.append({"page_id": pid, "success": False, "error": "Nicht gefunden"})
            continue

        if limit > 0 and state.prints_today() >= limit:
            results.append({"page_id": pid, "success": False, "error": "Tageslimit erreicht"})
            break

        result = await print_pdf(page["filepath"], printer)
        if result["success"]:
            state.add_print(page["id"], page["name"], result.get("printer", ""), result.get("job_id", ""))
            success += 1
        results.append({
            "page_id":   pid,
            "page_name": page["name"],
            "success":   result["success"],
            "error":     result.get("error", ""),
            "job_id":    result.get("job_id", ""),
        })

    logger.info(f"Batch print: {success}/{len(page_ids)} succeeded")
    return {"results": results, "success_count": success, "prints_today": state.prints_today()}


@app.get("/api/print/job/{job_id}")
async def get_job_status(job_id: str):
    """Return the tracked CUPS status for a job submitted in this session."""
    if job_id in job_statuses:
        return job_statuses[job_id]
    # Not in memory — ask CUPS directly (e.g. after an app restart)
    loop = asyncio.get_running_loop()
    state_str = await loop.run_in_executor(None, _get_job_state, job_id)
    return {"state": state_str, "job_id": job_id}


@app.get("/api/printer/diagnostics")
async def printer_diagnostics():
    """Return connectivity and CUPS diagnostics for the configured printer."""
    uri  = PRINTER_URI
    ip   = _extract_printer_ip(uri)
    name = state.config.get("default_printer", "") or os.getenv("PRINTER_NAME", "")
    loop = asyncio.get_running_loop()

    # TCP probes in parallel (2 s timeout each)
    port_9100, port_631 = False, False
    if ip:
        port_9100, port_631 = await asyncio.gather(
            loop.run_in_executor(None, _tcp_probe, ip, 9100, 2.0),
            loop.run_in_executor(None, _tcp_probe, ip, 631,  2.0),
        )

    # CUPS printer status
    cups_status = "unknown"
    try:
        r   = subprocess.run(["lpstat", "-p", name], capture_output=True, text=True, timeout=5)
        out = r.stdout.lower()
        if "idle" in out:
            cups_status = "idle"
        elif "processing" in out or "printing" in out:
            cups_status = "printing"
        elif "disabled" in out or "error" in out:
            cups_status = "error"
        elif r.returncode != 0 or not r.stdout.strip():
            cups_status = "not_found"
    except Exception:
        pass

    # Active CUPS jobs
    active_jobs: list[dict] = []
    try:
        r = subprocess.run(["lpstat", "-o"], capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            parts = line.split()
            if parts:
                active_jobs.append({"job_id": parts[0], "status": line.strip()})
    except Exception:
        pass

    # CUPS error log snippet (last 10 lines)
    cups_error_snippet = ""
    try:
        with open("/var/log/cups/error_log", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
            cups_error_snippet = "".join(lines[-10:]).strip()
    except Exception:
        pass

    # Most recent tracked job from this session
    last_job = None
    if job_statuses:
        last_id  = list(job_statuses.keys())[-1]
        last_job = job_statuses[last_id]

    return {
        "printer_name":       name,
        "printer_uri":        uri,
        "printer_ip":         ip,
        "port_9100_ok":       port_9100,
        "port_631_ok":        port_631,
        "cups_status":        cups_status,
        "cups_error_snippet": cups_error_snippet,
        "active_jobs":        active_jobs,
        "last_job":           last_job,
    }


# ---- API: Printers ----

@app.get("/api/printers")
async def list_printers():
    return {"printers": discover_printers(), "default": get_default_printer()}


@app.put("/api/printers/default")
async def set_default_printer(
    printer_name: str  = Query(...),
    auth:         bool = Depends(require_token),
):
    state.config["default_printer"] = printer_name
    state._save()
    try:
        subprocess.run(["lpadmin", "-d", printer_name], capture_output=True, timeout=5)
    except Exception as e:
        logger.warning(f"lpadmin -d failed: {e}")
    logger.info(f"Default printer set: {printer_name}")
    return {"success": True, "default_printer": printer_name}


# ---- API: Config ----

@app.get("/api/config")
async def get_config():
    return {
        "daily_limit":     state.get_daily_limit(),
        "default_printer": state.config.get("default_printer", ""),
        "total_pages":     len(state.pages),
        "prints_today":    state.prints_today(),
    }


@app.put("/api/config")
async def update_config(request: Request, auth: bool = Depends(require_token)):
    body = await request.json()
    if "daily_limit" in body:
        state.config["daily_limit"] = int(body["daily_limit"])
    if "default_printer" in body:
        state.config["default_printer"] = body["default_printer"]
    state._save()
    logger.info(f"Config updated: {state.config}")
    return {"success": True, "config": state.config}


# ---- API: History ----

@app.get("/api/history")
async def get_history(limit: int = Query(50, le=500)):
    history = list(reversed(state.print_history[-limit:]))
    return {"history": history, "total": len(state.print_history)}


# ---- API: Stats ----

@app.get("/api/stats")
async def get_stats():
    return {
        "total_pages":   len(state.pages),
        "total_prints":  len(state.print_history),
        "prints_today":  state.prints_today(),
        "daily_limit":   state.get_daily_limit(),
        "categories":    len(set(p["category"] for p in state.pages)),
        "favorites":     len(state.favorites),
        "last_print":    state.print_history[-1] if state.print_history else None,
    }


@app.get("/api/stats/heatmap")
async def stats_heatmap():
    """Return daily print counts for the heatmap calendar."""
    return {"daily_counts": state.daily_counts}


@app.get("/api/stats/leaderboard")
async def stats_leaderboard(limit: int = Query(10, le=50)):
    """Return the most-printed pages, ranked by print count."""
    counts: dict[str, int] = {}
    for h in state.print_history:
        pid = h["page_id"]
        counts[pid] = counts.get(pid, 0) + 1

    sorted_ids = sorted(counts.keys(), key=lambda x: counts[x], reverse=True)[:limit]
    result = []
    for pid in sorted_ids:
        page = next((p for p in state.pages if p["id"] == pid), None)
        result.append({
            "page_id":     pid,
            "page_name":   page["name"] if page else f"(gelöscht: {pid[:6]}…)",
            "thumbnail":   page["thumbnail"] if page else None,
            "category":    page["category"] if page else "",
            "print_count": counts[pid],
        })
    return {"leaderboard": result}


# ---- API: Backup / Restore ----

@app.get("/api/backup")
async def backup_config(auth: bool = Depends(require_token)):
    """Download the full config (history, favorites, page names) as JSON."""
    if not Path(CONFIG_FILE).exists():
        raise HTTPException(404, "Keine Konfiguration vorhanden")
    return FileResponse(
        CONFIG_FILE,
        media_type="application/json",
        filename=f"maldruck-backup-{date.today().isoformat()}.json",
    )


@app.post("/api/restore")
async def restore_config(request: Request, auth: bool = Depends(require_token)):
    """Restore config from a previously downloaded backup JSON."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Ungültiges Format")

    required = {"config", "print_history", "daily_counts", "favorites"}
    missing  = required - body.keys()
    if missing:
        raise HTTPException(400, f"Fehlende Felder: {missing}")

    try:
        Path(CONFIG_FILE).parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w") as f:
            json.dump(body, f, indent=2, default=str)
        state._load_config()
        logger.info("Config restored from backup")
        return {
            "success":  True,
            "history":  len(body.get("print_history", [])),
            "favorites": len(body.get("favorites", [])),
        }
    except Exception as e:
        logger.error(f"Restore failed: {e}")
        raise HTTPException(500, f"Wiederherstellung fehlgeschlagen: {e}")


# ---- API: Rescan ----

@app.post("/api/rescan")
async def rescan(auth: bool = Depends(require_token)):
    state.pages = scan_coloring_pages()
    asyncio.create_task(generate_thumbnails_background(state.pages))
    logger.info(f"Manual rescan: {len(state.pages)} pages, thumbnail generation started")
    return {"success": True, "total_pages": len(state.pages)}


# ---- API: Thumbnail Progress ----

@app.get("/api/thumbnail-progress")
async def thumbnail_progress():
    tp = state.thumb_progress
    return {
        "running": tp["running"],
        "done":    tp["done"],
        "total":   tp["total"],
        "percent": round(tp["done"] / tp["total"] * 100) if tp["total"] > 0 else 100,
    }


# ---- Health Check ----

@app.get("/api/health")
async def health():
    nfs_ok         = os.path.isdir(COLORING_DIR)
    upload_ok      = os.path.isdir(UPLOAD_DIR)
    printer_ok     = bool(get_default_printer())
    thumb_count    = len(list(Path(THUMBNAIL_DIR).glob("*.jpg"))) if Path(THUMBNAIL_DIR).exists() else 0
    missing_thumbs = max(0, len(state.pages) - thumb_count)
    return {
        "status":             "ok" if nfs_ok else "degraded",
        "nfs_mount":          nfs_ok,
        "upload_dir":         upload_ok,
        "coloring_dir":       COLORING_DIR,
        "printer_configured": printer_ok,
        "pages_indexed":      len(state.pages),
        "thumbnails_cached":  thumb_count,
        "thumbnails_missing": missing_thumbs,
        "thumb_generating":   state.thumb_progress["running"],
        "ha_webhook":         bool(HA_WEBHOOK_URL),
    }
