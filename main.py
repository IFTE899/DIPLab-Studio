"""DIPLab Studio backend: image state, editing tools and the DIP lab, exposed to the web UI through Eel."""
import base64
import functools
import io
import json
import os
import tempfile
import tkinter as tk
import urllib.error
import urllib.request
from tkinter import filedialog

import eel
import numpy as np
from PIL import Image, ImageCms, ImageEnhance, ImageFilter, ImageOps

try:                                   # HEIC / HEIF (iPhone photos) needs the extra package "pillow-heif"
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIC_OK = True
except Exception:
    HEIC_OK = False
HEIC_MISSING = "HEIC needs the pillow-heif package. Run:  python -m pip install pillow-heif"

eel.init("web")

# ---------------------------------------------------------------
# App state (lives in Python, the UI only displays it)
# ---------------------------------------------------------------
S = {"orig": None,          # picture as opened (used by Reset, compare and MSE/PSNR)
     "proc": None,          # current full-size picture
     "small": None,         # <= 1400 px copy of proc used for live previews
     "history": [], "redo": [],
     "meta": None,          # sRGB profile, DPI and EXIF carried into saved files
     "name": "photo", "fmt": "", "match_ref": None,
     "dirty": False}        # True when the picture has changes that were not saved
NO_IMAGE = {"error": "Please open an image first."}
MAX_PIXELS = 80_000_000          # largest picture a resize may produce
PREVIEW_SIDE = 1400              # longest side of the pictures sent to the browser
HISTORY_LIMIT = 20


def needs_image(fn):
    """Exposed functions that work on the open picture: answer with an error when none is open."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if S["proc"] is None:
            return NO_IMAGE
        return fn(*args, **kwargs)
    return wrapper

# ---------------------------------------------------------------
# Image formats we can read and write
# ---------------------------------------------------------------
FORMATS = {            # name -> default extension
    "PNG": ".png", "JPG": ".jpg", "WEBP": ".webp", "BMP": ".bmp",
    "TIFF": ".tif", "GIF": ".gif", "ICO": ".ico", "PDF": ".pdf", "HEIC": ".heic",
}
EXT_TO_FMT = {".png": "PNG", ".jpg": "JPG", ".jpeg": "JPG", ".webp": "WEBP", ".bmp": "BMP",
              ".tif": "TIFF", ".tiff": "TIFF", ".gif": "GIF", ".ico": "ICO", ".pdf": "PDF", ".heic": "HEIC", ".heif": "HEIC"}
IMAGE_TYPES = "*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff *.gif *.ico *.heic *.heif"
SAVE_TYPES = [("PNG image", "*.png"), ("JPEG image", "*.jpg"), ("WEBP image", "*.webp"), ("BMP image", "*.bmp"),
              ("TIFF image", "*.tif"), ("GIF image", "*.gif"), ("Icon", "*.ico"), ("PDF document", "*.pdf"), ("HEIC image", "*.heic")]


ALPHA_MODES = ("RGBA", "LA", "PA", "RGBa", "La")


def flat_rgb(img):
    """RGB copy; transparent areas are filled with white (for formats without transparency)."""
    if img.mode in ALPHA_MODES or "transparency" in img.info:
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return img.convert("RGB")


SRGB_NAME = "sRGB"
STRIP_GPS = True          # camera position is private: it is not copied into saved files
EXIF_LIMIT = 60000        # a JPEG header holds at most about 64 KB of EXIF


@functools.lru_cache(maxsize=1)
def _srgb_icc():
    """Bytes of a standard sRGB colour profile (None when the colour library is missing)."""
    try:
        return ImageCms.ImageCmsProfile(ImageCms.createProfile(SRGB_NAME)).tobytes()
    except Exception:
        return None


def _profile_space(icc):
    """Colour space an ICC profile describes: 'RGB', 'CMYK', 'GRAY', ... ('' if unreadable)."""
    try:
        return ImageCms.ImageCmsProfile(io.BytesIO(icc)).profile.xcolor_space.strip()
    except Exception:
        return ""


def _gray_to_8bit(im):
    """16-bit / 32-bit / float grey picture -> 8-bit 'L', scaled so the full range is kept."""
    a = np.asarray(im, dtype=np.float64)
    top = float(a.max()) if a.size else 0.0
    if im.mode.startswith("I;16"):
        a = a / 257.0                                   # 65535 -> 255
    elif im.mode == "F" and top <= 1.0:
        a = a * 255.0
    elif top > 65535:
        a = a / top * 255.0
    elif top > 255:
        a = a / 257.0
    return Image.fromarray(np.clip(np.rint(a), 0, 255).astype(np.uint8))


def to_srgb8(im, icc=None):
    """Any opened picture -> 8-bit RGB in sRGB.
    16-bit pictures are scaled (not clipped), transparency is flattened onto white, and a CMYK or RGB colour
    profile is converted to sRGB so the colours the user sees are the colours that get saved."""
    if im.mode.startswith(("I", "F")):
        im = _gray_to_8bit(im)
    if im.mode in ALPHA_MODES or "transparency" in im.info:
        im = flat_rgb(im)
    space = _profile_space(icc) if icc else ""
    if (space == "RGB" and im.mode == "RGB") or (space == "CMYK" and im.mode == "CMYK"):
        try:
            return ImageCms.profileToProfile(
                im, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile(SRGB_NAME),
                renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC, outputMode="RGB",
                flags=ImageCms.Flags.BLACKPOINTCOMPENSATION)
        except Exception:
            pass                                        # unreadable profile: fall back to a plain conversion
    return im.convert("RGB")


def read_exif(im):
    """EXIF block of an opened picture as bytes (None when it has none)."""
    try:
        exif = im.getexif()
        return exif.tobytes() if len(exif) else None
    except Exception:
        return None


def exif_for_save(meta, size):
    """EXIF for a saved file: orientation reset (the pixels are already turned), picture size updated, GPS removed."""
    raw = (meta or {}).get("exif")
    if not raw:
        return None
    try:
        exif = Image.Exif()
        exif.load(raw)
        exif[0x0112] = 1
        if STRIP_GPS:
            exif.pop(0x8825, None)
        sub = exif.get_ifd(0x8769)
        if 0xA002 in sub:
            sub[0xA002], sub[0xA003] = size
        data = exif.tobytes()
        return data if len(data) <= EXIF_LIMIT else None
    except Exception:
        return None


def save_extras(meta, size):
    """Keyword arguments that carry the colour profile, print size and EXIF into Image.save()."""
    extra = {}
    meta = meta or {}
    if meta.get("icc"):
        extra["icc_profile"] = meta["icc"]
    if meta.get("dpi"):
        extra["dpi"] = meta["dpi"]
    exif = exif_for_save(meta, size)
    if exif:
        extra["exif"] = exif
    return extra


def write_image(img, path, fmt=None, quality=90, meta=None):
    """Save a PIL image in the given format (or the one the file extension says). Returns the format name.
    meta = {"icc": colour profile bytes, "dpi": (x, y), "exif": EXIF bytes}; every format that can hold them gets them,
    so Save, Convert and Save resized copy all write the same information."""
    fmt = fmt or EXT_TO_FMT.get(os.path.splitext(path)[1].lower(), "PNG")
    q = max(1, min(100, int(quality)))
    extra = save_extras(meta, img.size)
    icc_only = {k: v for k, v in extra.items() if k == "icc_profile"}
    icc_exif = {k: v for k, v in extra.items() if k in ("icc_profile", "exif")}
    if fmt == "JPG":
        flat_rgb(img).save(path, "JPEG", quality=q, optimize=True, **extra)
    elif fmt == "WEBP":
        (img if img.mode in ("RGB", "RGBA") else img.convert("RGB")).save(path, "WEBP", quality=q, **icc_exif)
    elif fmt == "PNG":
        img.save(path, "PNG", compress_level=6, **extra)          # level 6 = fast; "optimize" was very slow on big photos
    elif fmt == "BMP":
        flat_rgb(img).save(path, "BMP")
    elif fmt == "TIFF":
        img.save(path, "TIFF", compression="tiff_lzw", **{k: v for k, v in extra.items() if k != "exif"})
    elif fmt == "GIF":
        flat_rgb(img).convert("P", palette=Image.Palette.ADAPTIVE, colors=256).save(path, "GIF")
    elif fmt == "ICO":
        side = max(img.size)
        canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
        canvas.paste(img.convert("RGBA"), ((side - img.width) // 2, (side - img.height) // 2))
        sizes = [(s, s) for s in (16, 24, 32, 48, 64, 128, 256) if s <= side] or [(side, side)]
        canvas.save(path, "ICO", sizes=sizes)
    elif fmt == "PDF":
        flat_rgb(img).save(path, "PDF", resolution=100.0)
    elif fmt == "HEIC":
        if not HEIC_OK:
            raise ValueError(HEIC_MISSING)
        (img if img.mode in ("RGB", "RGBA") else img.convert("RGB")).save(path, format="HEIF", quality=q, **icc_only)
    else:
        raise ValueError(f"Unknown format: {fmt}")
    return fmt


def ask_save_path(title="Save image", initialfile="", types=None):
    """Windows 'Save as' dialog. If no extension is typed, the one of the file type picked in the dialog is added
    (before, '.png' was always added, so choosing JPEG but typing only a name gave a PNG)."""
    types = types or SAVE_TYPES
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    picked = tk.StringVar(root)
    try:
        path = filedialog.asksaveasfilename(parent=root, title=title, initialfile=initialfile, filetypes=types, typevariable=picked)
        label = picked.get()
    finally:
        root.destroy()
    if not path:
        return ""
    if os.path.splitext(path)[1].lower() not in EXT_TO_FMT:
        pattern = next((pat for name, pat in types if name == label), types[0][1])
        path += pattern.replace("*", "")
    return path


def to_url(img, max_side=PREVIEW_SIDE):
    """PIL image -> data URL the browser can show."""
    im = img.copy()
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def set_proc(img):
    S["proc"] = img.convert("RGB")
    small = S["proc"].copy()
    small.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))  # working copy for live previews (same size as the picture shown on screen)
    S["small"] = small


def format_of(name, im=None):
    """Format name of a picture (PNG, JPG, HEIC, ...) from its file name, or from the file itself."""
    fmt = EXT_TO_FMT.get(os.path.splitext(str(name))[1].lower())
    if not fmt and im is not None:
        fmt = {"JPEG": "JPG", "HEIF": "HEIC"}.get(im.format or "", im.format or "")
    return fmt or "PNG"


def state(msg, with_original=False):
    w, h = S["proc"].size
    out = {
        "processed": to_url(S["proc"]),
        "size": f"{w} x {h}",
        "status": msg,
        "fmt": S.get("fmt", ""),
        "dirty": S["dirty"],
    }
    if with_original:
        out["original"] = to_url(S["orig"])
    return out


def commit(img, action):
    S["history"].append(S["proc"].copy())
    if len(S["history"]) > HISTORY_LIMIT:
        S["history"].pop(0)
    S["redo"].clear()
    S["dirty"] = True
    set_proc(img)
    return state(f"Applied: {action}")


def dialog(fn, **kw):
    """Native Windows file dialog."""
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return fn(parent=root, **kw)
    finally:
        root.destroy()


def shift_rgb(img, dr, dg, db):
    data = np.array(img).astype(np.int16)
    data[:, :, 0] += dr
    data[:, :, 1] += dg
    data[:, :, 2] += db
    return Image.fromarray(np.clip(data, 0, 255).astype(np.uint8))


# ---------------------------------------------------------------
# Open / Save
# ---------------------------------------------------------------
def _open_error(e, name):
    """Error message for a picture that could not be opened (explains missing HEIC support)."""
    if HEIC_OK or not str(name).lower().endswith((".heic", ".heif")):
        return {"error": str(e)}
    return {"error": HEIC_MISSING}


def _open_picture(im, name):
    """Make an opened PIL image the working picture: remember its profile, name and format, reset the history."""
    S["meta"] = {"icc": _srgb_icc(), "dpi": im.info.get("dpi"), "exif": read_exif(im)}
    S["name"] = os.path.splitext(os.path.basename(name))[0] or "photo"
    S["fmt"] = format_of(name, im)
    img = to_srgb8(ImageOps.exif_transpose(im), im.info.get("icc_profile")).copy()
    S["orig"] = img.copy()
    S["dirty"] = False
    S["history"].clear()
    S["redo"].clear()
    set_proc(img)


@eel.expose
def pick_open():
    path = dialog(
        filedialog.askopenfilename,
        filetypes=[("Image Files", IMAGE_TYPES), ("All Files", "*.*")],
    )
    if not path:
        return {"cancelled": True}
    try:
        with Image.open(path) as im:
            _open_picture(im, path)
    except Exception as e:
        return _open_error(e, path)
    return state(f"Loaded: {path}", with_original=True)


@eel.expose
def open_data(data_url, name="dropped image"):
    """Open an image that was dragged into the window (sent as a data URL)."""
    try:
        raw = base64.b64decode(data_url.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as im:
            _open_picture(im, name)
    except Exception as e:
        return _open_error(e, name)
    return state(f"Loaded: {name}", with_original=True)


@eel.expose
@needs_image
def save_image(quality=90):
    """Save the picture. quality (10-100) is used for JPEG, WEBP and HEIC."""
    path = ask_save_path("Save image", f"{S['name']}-edited")
    if not path:
        return {"cancelled": True}
    try:
        fmt = write_image(S["proc"], path, quality=quality, meta=S["meta"])
        S["dirty"] = False
        w, h = S["proc"].size
        return {"status": f"Saved: {path} ({fmt}, {os.path.getsize(path) / 1024:.0f} KB, {w} x {h} px)", "dirty": False}
    except PermissionError:
        return {"error": "Cannot save there. Is the file open in another program, or is the folder protected?"}
    except Exception as e:
        return {"error": f"Could not save: {e}"}


# ---------------------------------------------------------------
# Colour, masking, expand and AI tools
# ---------------------------------------------------------------
def auto_colour_array(img):
    """Automatic colour correction: trims the extreme 0.5% on each side of every channel (auto levels),
    then pulls the average of the three channels toward the same grey (grey-world white balance).
    Statistics come from a sample of the picture, so this is fast on large photos."""
    a = np.asarray(img.convert("RGB")).astype(np.float32)
    sub = a[::4, ::4].reshape(-1, 3)
    lo = np.percentile(sub, 0.5, axis=0)
    hi = np.percentile(sub, 99.5, axis=0)
    scale = 255.0 / np.maximum(hi - lo, 1.0)
    out = np.clip((a - lo) * scale, 0, 255)
    means = np.clip((sub - lo) * scale, 0, 255).mean(axis=0)
    gains = np.clip(means.mean() / np.maximum(means, 1.0), 0.85, 1.18)   # limited so the picture never looks overdone
    return Image.fromarray(np.clip(out * gains, 0, 255).astype(np.uint8))


def _mask_from_url(url, size):
    # the painted mask arrives as a PNG; its alpha channel is the selection. None = nothing painted
    if not url:
        return None
    raw = base64.b64decode(url.split(",", 1)[1])
    alpha = Image.open(io.BytesIO(raw)).convert("RGBA").split()[3]
    if alpha.getextrema()[1] == 0:
        return None
    return alpha.resize(size).filter(ImageFilter.GaussianBlur(3))


def t_local(img, mask_img, p):
    # exposure, saturation and warmth applied only where the mask is white (no mask = whole picture)
    base = np.asarray(img.convert("RGB")).astype(np.float32)
    e = float(p.get("exposure", 0)); sat = float(p.get("sat", 0)); wm = float(p.get("warm", 0))
    adj = base * (2 ** (e / 100))
    gray = (0.299 * adj[..., 0] + 0.587 * adj[..., 1] + 0.114 * adj[..., 2])[..., None]
    adj = gray + (adj - gray) * (1 + sat / 100)
    adj[..., 0] *= 1 + 0.2 * wm / 100
    adj[..., 2] *= 1 - 0.2 * wm / 100
    adj = np.clip(adj, 0, 255)
    m = np.ones(base.shape[:2], np.float32) if mask_img is None else np.asarray(mask_img).astype(np.float32) / 255
    m = m[..., None]
    return Image.fromarray(np.clip(base * (1 - m) + adj * m, 0, 255).astype(np.uint8))


def t_expand(img, l, r, t, b):
    # adds pixels on each side: mirrored picture pixels, softened further from the original edge
    a = np.asarray(img.convert("RGB"))
    H, W = a.shape[:2]
    l, r, t, b = [max(0, min(int(x), 3000)) for x in (l, r, t, b)]
    try:
        pad = np.pad(a, ((t, b), (l, r), (0, 0)), mode="reflect")
    except ValueError:
        pad = np.pad(a, ((t, b), (l, r), (0, 0)), mode="edge")
    soft = np.asarray(Image.fromarray(pad).filter(ImageFilter.GaussianBlur(24))).astype(np.float32)
    ph, pw = pad.shape[:2]
    ys = np.arange(ph)[:, None]
    xs = np.arange(pw)[None, :]
    dy = np.maximum(np.maximum(t - ys, ys - (t + H - 1)), 0).astype(np.float32)
    dx = np.maximum(np.maximum(l - xs, xs - (l + W - 1)), 0).astype(np.float32)
    dist = np.sqrt(dy ** 2 + dx ** 2)
    span = float(max(l, r, t, b, 1))
    wgt = np.clip(dist / span, 0, 1)[..., None] * 0.6
    out = pad.astype(np.float32) * (1 - wgt) + soft * wgt
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


@eel.expose
@needs_image
def local_apply(mask_url, exposure, sat, warm):
    img = S["proc"]
    m = _mask_from_url(mask_url, img.size)
    return commit(t_local(img, m, {"exposure": exposure, "sat": sat, "warm": warm}), "Local adjust")


@eel.expose
@needs_image
def expand_apply(l, r, t, b):
    return commit(t_expand(S["proc"], l, r, t, b), "Expand image")


def t_remove(img, mask):
    # Fills the painted spot by spreading the colours around it inward (smooth fill, not AI).
    # Works on small spots and plain areas; big busy areas look smudgy.
    W, H = img.size
    k = min(1.0, 600 / max(W, H))
    sw, sh = max(2, round(W * k)), max(2, round(H * k))
    small = np.asarray(img.convert("RGB").resize((sw, sh), Image.LANCZOS)).astype(np.float32)
    msk = mask.resize((sw, sh)).point(lambda v: 255 if v > 40 else 0).filter(ImageFilter.MaxFilter(3))
    m = np.asarray(msk) > 0
    if not m.any():
        return img.convert("RGB")
    fill = small.copy()
    known = ~m
    fill[m] = small[known].mean(axis=0) if known.any() else 128.0
    for _ in range(400):
        p = np.pad(fill, ((1, 1), (1, 1), (0, 0)), mode="edge")
        nb = (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:]) * 0.25
        fill[m] = nb[m]
    fill_full = np.asarray(Image.fromarray(np.clip(fill, 0, 255).astype(np.uint8)).resize((W, H), Image.BICUBIC)).astype(np.float32)
    base = np.asarray(img.convert("RGB")).astype(np.float32)
    w = mask.point(lambda v: 255 if v > 40 else 0).filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(2))
    w = np.asarray(w).astype(np.float32)[..., None] / 255
    return Image.fromarray(np.clip(base * (1 - w) + fill_full * w, 0, 255).astype(np.uint8))


@eel.expose
@needs_image
def remove_apply(mask_url):
    m = _mask_from_url(mask_url, S["proc"].size)
    if m is None:
        return {"error": "Paint over the spot you want to remove first."}
    return commit(t_remove(S["proc"], m), "Remove")


@eel.expose
def expand_preview(l, r, t, b):
    # quick preview on the small copy of the picture, with the pixel amounts scaled to match
    if S["small"] is None or S["proc"] is None:
        return NO_IMAGE
    sx = S["small"].size[0] / S["proc"].size[0]
    sl = [round(float(v) * sx) for v in (l, r, t, b)]
    out = t_expand(S["small"], *sl)
    return {"preview": to_url(out), "info": f"Preview: left {int(l)}, right {int(r)}, top {int(t)}, bottom {int(b)} px"}


# ---- AI generative fill / expand (Google Gemini image model, user supplies the API key) ----
AI_DEFAULT_MODEL = "gemini-2.5-flash-image"


AI_SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".diplab_studio_ai.json")


def _ai_settings():
    """Saved AI settings as a dict ({} when there are none)."""
    try:
        with open(AI_SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _ai_credentials():
    """(API key, model name); the key is "" when none was saved."""
    st = _ai_settings()
    return st.get("gemini_key", ""), st.get("model", AI_DEFAULT_MODEL)


@eel.expose
def ai_get_settings():
    st = _ai_settings()
    return {"key": st.get("gemini_key", ""), "model": st.get("model", AI_DEFAULT_MODEL)}


@eel.expose
def ai_save_settings(key, model):
    data = {"gemini_key": (key or "").strip(), "model": (model or AI_DEFAULT_MODEL).strip() or AI_DEFAULT_MODEL}
    with open(AI_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return {"status": "Saved AI settings."}


def _gemini_image(parts, key, model):
    """Sends text + image parts to Gemini and returns the image it generates (PIL RGB)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": parts}],
            "generationConfig": {"responseModalities": ["TEXT", "IMAGE"]}}
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"AI service error {e.code}: {e.read().decode('utf-8', 'ignore')[:300]}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"No connection to the AI service ({e.reason}). Check the internet.")
    for cand in data.get("candidates", []):
        for part in cand.get("content", {}).get("parts", []):
            inline = part.get("inlineData") or part.get("inline_data")
            if inline and inline.get("data"):
                return Image.open(io.BytesIO(base64.b64decode(inline["data"]))).convert("RGB")
    raise RuntimeError("The AI did not return an image. Try again, or change the description.")


def _ai_image_part(img, max_side=1536):
    im = img.convert("RGB").copy()
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92)
    return {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(buf.getvalue()).decode()}}


@eel.expose
@needs_image
def ai_fill(mask_url, text=""):
    key, model = _ai_credentials()
    if not key:
        return {"error": "Add your Gemini API key first (click AI settings)."}
    img = S["proc"].convert("RGB")
    mask = _mask_from_url(mask_url, img.size)
    if mask is None:
        return {"error": "Paint over the object or area you want to replace first."}
    m = np.asarray(mask).astype(np.float32) / 255
    marked = np.asarray(img).copy()
    marked[m > 0.5] = [255, 0, 255]
    prompt = ("The pure magenta (#FF00FF) area marks what to replace. Replace it with realistic content that matches "
              "the surrounding background, texture, lighting, shadows and perspective. Remove any object or person that "
              "was there completely. Keep every other pixel the same. Return the full image at the same size and framing.")
    if (text or "").strip():
        prompt += f" Fill the magenta area with: {text.strip()}."
    try:
        gen = _gemini_image([{"text": prompt}, _ai_image_part(Image.fromarray(marked))], key, model)
    except RuntimeError as e:
        return {"error": str(e)}
    gen = gen.resize(img.size, Image.LANCZOS)
    base = np.asarray(img).astype(np.float32)
    g = np.asarray(gen).astype(np.float32)
    out = base * (1 - m[..., None]) + g * m[..., None]
    return commit(Image.fromarray(np.clip(out, 0, 255).astype(np.uint8)), "AI generative fill")


@eel.expose
@needs_image
def ai_expand(l, r, t, b, text=""):
    key, model = _ai_credentials()
    if not key:
        return {"error": "Add your Gemini API key first (click AI settings)."}
    l, r, t, b = [max(0, min(int(float(x)), 2000)) for x in (l, r, t, b)]
    if l + r + t + b == 0:
        return {"error": "Move a slider first."}
    img = S["proc"].convert("RGB")
    W, H = img.size
    CW, CH = W + l + r, H + t + b
    canvas = Image.new("RGB", (CW, CH), (255, 0, 255))
    canvas.paste(img, (l, t))
    prompt = ("The pure magenta (#FF00FF) border is empty. Extend this scene outward into the magenta area so it looks "
              "like one continuous photo: continue the background, ground, sky, objects, lighting and perspective naturally. "
              "Keep the central area unchanged. Return the full image at the same size.")
    if (text or "").strip():
        prompt += f" Extra detail for the new area: {text.strip()}."
    try:
        gen = _gemini_image([{"text": prompt}, _ai_image_part(canvas, max_side=1536)], key, model)
    except RuntimeError as e:
        return {"error": str(e)}
    out = gen.resize((CW, CH), Image.LANCZOS)
    out.paste(img, (l, t))                                  # the original pixels stay exactly as they were
    return commit(out, "AI expand")


@eel.expose
@needs_image
def protect_apply(strength_name="medium"):
    try:
        import torch          # noqa: F401
        import diffusers      # noqa: F401
        import protect
    except ImportError as e:
        return {"error": f"Missing package '{e.name}'. Install it in the app's .venv (see PROTECT_SETUP.txt), then restart the app."}
    # strength -> (max change per pixel, number of attack steps); "strong" matches the PhotoGuard demo settings
    # (max change per pixel, attack steps, working size in pixels): smaller working size = faster
    strength, iters, size = {"light": (0.03, 40, 256), "medium": (0.06, 100, 320),
                             "strong": (0.12, 200, 384)}.get(strength_name, (0.06, 100, 320))
    try:
        out = protect.protect_image(S["proc"], strength=strength, iters=iters, max_side=size)
    except Exception as e:
        return {"error": f"Protect failed: {e}"}
    return commit(out, "Protect from AI")


@eel.expose
@needs_image
def auto_colour():
    return commit(auto_colour_array(S["proc"]), "Auto Colour")


# ---------------------------------------------------------------
# Crop and looks
# ---------------------------------------------------------------
@eel.expose
def crop(x0, y0, x1, y1):
    """Custom crop. Coordinates are fractions (0-1) of the current image."""
    if S["proc"] is None:
        return NO_IMAGE
    w, h = S["proc"].size
    left = max(0, int(round(x0 * w)))
    top = max(0, int(round(y0 * h)))
    right = min(w, int(round(x1 * w)))
    bottom = min(h, int(round(y1 * h)))
    if right - left < 2 or bottom - top < 2:
        return {"error": "Crop area is too small."}
    return commit(S["proc"].crop((left, top, right, bottom)), "Custom Crop")


def apply_look(img, name):
    img = img.convert("RGB")
    if name == "Portrait":
        img = ImageEnhance.Brightness(img).enhance(1.08)
        img = ImageEnhance.Color(img).enhance(0.92)
    elif name == "Vintage":
        img = ImageEnhance.Color(img).enhance(0.65)
        img = shift_rgb(img, 18, 8, -12)
    elif name == "Warm":
        img = shift_rgb(img, 20, 0, -14)
    elif name == "Cool":
        img = shift_rgb(img, -12, 0, 20)
    elif name == "Cinematic":
        img = ImageEnhance.Contrast(img).enhance(1.25)
        img = ImageEnhance.Color(img).enhance(0.8)
    elif name == "Black & White":
        img = ImageOps.grayscale(img).convert("RGB")
    return img


# ---------------------------------------------------------------
# Slider adjustments (live preview + apply)
# ---------------------------------------------------------------
def adjust(img, v):
    img = ImageEnhance.Brightness(img).enhance(max(0.01, 1 + v["Brightness"] / 100))
    img = ImageEnhance.Contrast(img).enhance(max(0.01, 1 + v["Contrast"] / 100))
    img = ImageEnhance.Color(img).enhance(max(0, 1 + v["Saturation"] / 100))
    img = ImageEnhance.Sharpness(img).enhance(max(0, 1 + v["Sharpness"] / 50))
    warmth = int(v["Warmth"])
    if warmth:
        img = shift_rgb(img, warmth // 2, 0, -(warmth // 2))
    return img


@eel.expose
def preview(values):
    if S["small"] is None:
        return NO_IMAGE
    return {"preview": to_url(adjust(S["small"], values))}


@eel.expose
@needs_image
def apply_adjust(values):
    return commit(adjust(S["proc"], values), "Tune Image")


# ---------------------------------------------------------------
# History
# ---------------------------------------------------------------
@eel.expose
@needs_image
def undo():
    if not S["history"]:
        return {"status": "Nothing to undo"}
    S["redo"].append(S["proc"].copy())
    set_proc(S["history"].pop())
    S["dirty"] = bool(S["history"])
    return state("Undo completed")


@eel.expose
@needs_image
def redo():
    if not S["redo"]:
        return {"status": "Nothing to redo"}
    S["history"].append(S["proc"].copy())
    set_proc(S["redo"].pop())
    S["dirty"] = True
    return state("Redo completed")


@eel.expose
def reset():
    if S["orig"] is None:
        return NO_IMAGE
    return commit(S["orig"].copy(), "Reset to Original")


# ---------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------
def hist(img):
    arr = np.array(img)
    return [np.bincount(arr[:, :, c].ravel(), minlength=256).tolist() for c in range(3)]


@eel.expose
@needs_image
def histogram():
    return {"orig": hist(S["orig"]), "proc": hist(S["proc"])}


@eel.expose
@needs_image
def profile():
    gray = np.array(S["proc"].convert("L"))
    return {"row": gray[gray.shape[0] // 2, :].tolist()}


# ---------------------------------------------------------------
# Digital image processing lab operations
# ---------------------------------------------------------------
def _gray_array(img):
    return np.asarray(ImageOps.grayscale(img.convert("RGB")), dtype=np.float32)


def _conv2(a, kernel):
    k = np.asarray(kernel, dtype=np.float32)
    if k.ndim != 2 or k.shape[0] != k.shape[1] or k.shape[0] not in (3, 5):
        raise ValueError("Kernel must be a 3 x 3 or 5 x 5 grid")
    pad = k.shape[0] // 2
    src = np.pad(a, ((pad, pad), (pad, pad), (0, 0)) if a.ndim == 3 else ((pad, pad), (pad, pad)), mode="reflect")
    out = np.zeros_like(a, dtype=np.float32)
    for y in range(k.shape[0]):
        for x in range(k.shape[1]):
            out += src[y:y+a.shape[0], x:x+a.shape[1]] * k[y, x]
    return out


def _rgb8(a):
    a = np.asarray(a)
    if a.ndim == 2:
        a = np.repeat(a[:, :, None], 3, axis=2)
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).convert("RGB")


SOBEL_X = [[-1, 0, 1], [-2, 0, 2], [-1, 0, 1]]
SOBEL_Y = [[-1, -2, -1], [0, 0, 0], [1, 2, 1]]
PREWITT_X = [[-1, 0, 1], [-1, 0, 1], [-1, 0, 1]]
PREWITT_Y = [[-1, -1, -1], [0, 0, 0], [1, 1, 1]]
LAPLACIAN = [[0, 1, 0], [1, -4, 1], [0, 1, 0]]
GRADIENT_KERNELS = {"Sobel": (SOBEL_X, SOBEL_Y), "Prewitt": (PREWITT_X, PREWITT_Y)}
HYSTERESIS_STEPS = 8          # how far (in pixels) a weak edge may be from a strong one and still be kept


def _non_max_suppression(mag, angle):
    """Keep a pixel only if it is at least as strong as its two neighbours on the gradient line (angle in degrees, 0-180)."""
    p = np.pad(mag, 1)
    out = np.zeros_like(mag)
    for y in range(mag.shape[0]):
        for x in range(mag.shape[1]):
            d = angle[y, x]
            if d < 22.5 or d >= 157.5:
                a, b = p[y + 1, x], p[y + 1, x + 2]
            elif d < 67.5:
                a, b = p[y, x + 2], p[y + 2, x]
            elif d < 112.5:
                a, b = p[y, x], p[y + 2, x + 2]
            else:
                a, b = p[y, x + 1], p[y + 2, x + 1]
            if mag[y, x] >= a and mag[y, x] >= b:
                out[y, x] = mag[y, x]
    return out


def _hysteresis(strong, weak):
    """Keep weak edge pixels that touch a strong edge, growing one pixel per step."""
    edge = strong.copy()
    for _ in range(HYSTERESIS_STEPS):
        grown = np.zeros_like(edge)
        grown[1:] |= edge[:-1]
        grown[:-1] |= edge[1:]
        grown[:, 1:] |= edge[:, :-1]
        grown[:, :-1] |= edge[:, 1:]
        nxt = edge | (grown & weak)
        if np.array_equal(nxt, edge):
            break
        edge = nxt
    return edge


def _canny(gray, threshold):
    """Canny-like detector: Gaussian smoothing, Sobel magnitude, non-maximum suppression, hysteresis."""
    smooth = np.asarray(Image.fromarray(np.uint8(np.clip(gray, 0, 255))).filter(ImageFilter.GaussianBlur(1.2)), dtype=np.float32)
    gx, gy = _conv2(smooth, SOBEL_X), _conv2(smooth, SOBEL_Y)
    mag = np.hypot(gx, gy)
    angle = (np.rad2deg(np.arctan2(gy, gx)) + 180) % 180
    thin = _non_max_suppression(mag, angle)
    high = max(float(threshold), float(thin.max()) * 0.18)
    low = high * 0.4
    return _rgb8(_hysteresis(thin >= high, thin >= low).astype(np.uint8) * 255)


def _edges(img, method, threshold=80):
    gray = _gray_array(img)
    if method in GRADIENT_KERNELS:
        kx, ky = GRADIENT_KERNELS[method]
        mag = np.hypot(_conv2(gray, kx), _conv2(gray, ky))
        return _rgb8(mag / max(float(mag.max()), 1) * 255)
    if method == "Laplacian":
        return _rgb8(np.abs(_conv2(gray, LAPLACIAN)))
    return _canny(gray, threshold)


def _channels(img, space):
    a = np.asarray(img.convert("RGB"), dtype=np.float32) / 255
    if space == "HSV":
        mx, mn = a.max(2), a.min(2); d = mx - mn
        h = np.zeros_like(mx); nz = d > 1e-8
        r,g,b = a[:,:,0],a[:,:,1],a[:,:,2]
        m = nz & (mx == r); h[m] = ((g[m]-b[m])/d[m]) % 6
        m = nz & (mx == g); h[m] = (b[m]-r[m])/d[m] + 2
        m = nz & (mx == b); h[m] = (r[m]-g[m])/d[m] + 4
        return [("Hue", h/6*255), ("Saturation", np.divide(d,mx,out=np.zeros_like(d),where=mx>0)*255), ("Value", mx*255)]
    if space == "YCbCr":
        x = a*255; y = .299*x[:,:,0]+.587*x[:,:,1]+.114*x[:,:,2]
        return [("Y",y),("Cb",np.clip(128-.168736*x[:,:,0]-.331264*x[:,:,1]+.5*x[:,:,2],0,255)),("Cr",np.clip(128+.5*x[:,:,0]-.418688*x[:,:,1]-.081312*x[:,:,2],0,255))]
    # sRGB -> linear RGB -> XYZ D65 -> CIE Lab
    lin = np.where(a <= .04045, a/12.92, ((a+.055)/1.055)**2.4)
    xyz = lin @ np.array([[.4124564,.3575761,.1804375],[.2126729,.7151522,.0721750],[.0193339,.1191920,.9503041]],dtype=np.float32).T
    xyz /= np.array([.95047,1,1.08883],dtype=np.float32)
    f = np.where(xyz > .008856, np.cbrt(xyz), 7.787*xyz + 16/116)
    L = np.clip((116*f[:,:,1]-16)*255/100,0,255); aa = np.clip(500*(f[:,:,0]-f[:,:,1])+128,0,255); bb=np.clip(200*(f[:,:,1]-f[:,:,2])+128,0,255)
    return [("L",L),("a",aa),("b",bb)]


@eel.expose
def lab_reference():
    """Choose the reference picture used by histogram matching."""
    path = dialog(filedialog.askopenfilename, filetypes=[("Image Files", IMAGE_TYPES), ("All Files", "*.*")])
    if not path:
        return {"cancelled": True}
    try:
        with Image.open(path) as im:
            ref = to_srgb8(ImageOps.exif_transpose(im), im.info.get("icc_profile")).copy()
        S["match_ref"] = ref
        return {"status": f"Reference selected: {os.path.basename(path)}", "preview": to_url(ref)}
    except Exception as e:
        return {"error": str(e)}


# Each lab operation takes (image, params) and returns a new PIL image.
def _lab_edge(img, p):
    return _edges(img, p.get("method", "Sobel"), float(p.get("threshold", 80)))


def _lab_kernel(img, p):
    return _rgb8(_conv2(np.asarray(img, dtype=np.float32), p.get("kernel")))


def _lab_intensity(img, p):
    g = _gray_array(img)
    mode = p.get("mode", "Gamma")
    val = max(float(p.get("value", 1)), .01)
    x = g / 255
    if mode == "Gamma":
        z = 255 * np.power(x, 1 / val)
    elif mode == "Log":
        z = 255 * np.log1p(x * 9) / np.log(10)
    elif mode == "Power-law":
        z = 255 * np.power(x, val)
    elif mode == "Bit-plane":
        z = ((g.astype(np.uint8) >> int(val)) & 1) * 255
    else:                                                       # intensity-level slicing
        lo, hi = map(float, p.get("range", [80, 160]))
        z = np.where((g >= lo) & (g <= hi), 255, 0)
    return _rgb8(z)


def _lab_noise(img, p):
    rng = np.random.default_rng()
    z = np.asarray(img, dtype=np.float32).copy()
    amount = float(p.get("amount", .05))
    if p.get("noise") == "Gaussian":
        z += rng.normal(0, amount * 255, z.shape)
    else:                                                       # salt and pepper
        hit = rng.random(z.shape[:2]) < amount
        salt = rng.random(z.shape[:2]) < .5
        z[hit] = np.where(salt[hit, None], 255, 0)
    return _rgb8(z)


def _lab_denoise(img, p):
    return img.filter(ImageFilter.MedianFilter(3) if p.get("filter") == "Median" else ImageFilter.BoxBlur(1))


def _lab_frequency(img, p):
    gray = _gray_array(img)
    h, w = gray.shape
    spectrum = np.fft.fftshift(np.fft.fft2(gray))
    yy, xx = np.ogrid[:h, :w]
    dist = np.sqrt((yy - h / 2) ** 2 + (xx - w / 2) ** 2)
    cutoff = max(1, float(p.get("cutoff", 30)))
    order = max(1, float(p.get("order", 2)))
    kind = p.get("filter", "Gaussian")
    if kind == "Ideal":
        low = (dist <= cutoff).astype(float)
    elif kind == "Butterworth":
        low = 1 / (1 + (dist / cutoff) ** (2 * order))
    else:
        low = np.exp(-(dist * dist) / (2 * cutoff * cutoff))
    low_pass = p.get("pass") == "Low-pass"
    result = np.fft.ifft2(np.fft.ifftshift(spectrum * (low if low_pass else 1 - low))).real
    if not low_pass:
        result = result + 128           # high-pass has no average brightness: centre it on mid-grey (else half of it is clipped to black)
    return _rgb8(result)


def _morph(binary, dilate):
    """One 3 x 3 binary dilation (dilate=True) or erosion."""
    h, w = binary.shape
    pad = np.pad(binary, 1, constant_values=0 if dilate else 1)
    shifted = [pad[y:y + h, x:x + w] for y in range(3) for x in range(3)]
    return np.logical_or.reduce(shifted) if dilate else np.logical_and.reduce(shifted)


def _lab_morphology(img, p):
    binary = np.asarray(ImageOps.grayscale(img)) > int(p.get("threshold", 127))
    op = p.get("operation", "Erosion")
    if op == "Erosion":
        z = _morph(binary, False)
    elif op == "Dilation":
        z = _morph(binary, True)
    elif op == "Opening":
        z = _morph(_morph(binary, False), True)
    else:                                                       # closing
        z = _morph(_morph(binary, True), False)
    return _rgb8(z.astype(np.uint8) * 255)


def _match_channel(src, ref):
    """Histogram-match one 8-bit channel (2-D array) to the reference channel."""
    values, inverse, counts = np.unique(src.ravel(), return_inverse=True, return_counts=True)
    src_cdf = np.cumsum(counts).astype(float)
    src_cdf /= src_cdf[-1]
    ref_values, ref_counts = np.unique(ref.ravel(), return_counts=True)
    ref_cdf = np.cumsum(ref_counts).astype(float)
    ref_cdf /= ref_cdf[-1]
    mapped = np.interp(src_cdf, ref_cdf, np.arange(len(ref_values)))
    return ref_values[mapped[inverse].astype(int)].reshape(src.shape)


def _lab_match(img, p):
    ref = S.get("match_ref")
    if ref is None:
        raise ValueError("Choose a reference image first")
    src = np.asarray(img)
    dst = np.asarray(ref.resize(img.size))
    out = np.empty_like(src)
    for c in range(3):
        out[:, :, c] = _match_channel(src[:, :, c], dst[:, :, c])
    return Image.fromarray(out.astype(np.uint8))


INTERPOLATION = {"Nearest": Image.Resampling.NEAREST, "Bilinear": Image.Resampling.BILINEAR,
                 "Bicubic": Image.Resampling.BICUBIC, "Lanczos": Image.Resampling.LANCZOS}


def _lab_resize_interp(img, p):
    pct = max(1, min(400, float(p.get("percent", 50))))
    w, h = img.size
    nw, nh = max(1, round(w * pct / 100)), max(1, round(h * pct / 100))
    if nw * nh > MAX_PIXELS:
        raise ValueError("The resized image would be too large (limit: 80 megapixels)")
    return img.resize((nw, nh), INTERPOLATION[p.get("method", "Lanczos")])


def _nearest_centre(pixels, centres):
    return ((pixels[:, None, :] - centres[None, :, :]) ** 2).sum(2).argmin(1)


def _lab_quantize(img, p):
    """K-means colour quantization (centres learned from a 30,000-pixel sample, 12 rounds)."""
    n = max(2, min(32, int(p.get("colors", 8))))
    pixels = np.asarray(img, dtype=np.float32).reshape(-1, 3)
    rng = np.random.default_rng(7)
    sample = pixels if len(pixels) <= 30000 else pixels[rng.choice(len(pixels), 30000, replace=False)]
    centres = sample[rng.choice(len(sample), min(n, len(sample)), replace=False)].copy()
    for _ in range(12):
        labels = _nearest_centre(sample, centres)
        sums = np.zeros_like(centres)
        counts = np.bincount(labels, minlength=len(centres))
        np.add.at(sums, labels, sample)
        centres = np.divide(sums, counts[:, None], out=centres.copy(), where=counts[:, None] > 0)
    labels = np.empty(len(pixels), dtype=np.int32)
    for start in range(0, len(pixels), 100000):                 # in blocks, to keep memory low
        block = pixels[start:start + 100000]
        labels[start:start + len(block)] = _nearest_centre(block, centres)
    return _rgb8(centres[labels].reshape(img.height, img.width, 3))


def _lab_metric(img):
    """MSE and PSNR of the current picture against the original."""
    orig = np.asarray(S["orig"].resize(img.size), dtype=np.float32)
    cur = np.asarray(img, dtype=np.float32)
    mse = float(np.mean((orig - cur) ** 2))
    return {"mse": mse, "psnr": float("inf") if mse == 0 else float(20 * np.log10(255 / np.sqrt(mse)))}


LAB_OPS = {"edge": _lab_edge, "kernel": _lab_kernel, "intensity": _lab_intensity, "noise": _lab_noise,
           "denoise": _lab_denoise, "frequency": _lab_frequency, "morphology": _lab_morphology,
           "match": _lab_match, "resize_interp": _lab_resize_interp, "quantize": _lab_quantize}


@eel.expose
@needs_image
def lab_apply(kind, params=None):
    img = S["proc"].convert("RGB")
    try:
        if kind == "metric":
            return _lab_metric(img)
        if kind not in LAB_OPS:
            raise ValueError("Unknown lab operation")
        out = LAB_OPS[kind](img, params or {})
    except Exception as e:
        return {"error": str(e)}
    return commit(out, kind.replace("_", " ").title())


@eel.expose
@needs_image
def lab_channels(space):
    try:
        ch=_channels(S["proc"],space)
        return {"channels":[{"name":n,"url":to_url(_rgb8(v),500)} for n,v in ch]}
    except Exception as e: return {"error":str(e)}


@eel.expose
@needs_image
def lab_spectrum():
    g=_gray_array(S["proc"]); spec=np.log1p(np.abs(np.fft.fftshift(np.fft.fft2(g)))); spec=spec/spec.max()*255
    return {"url":to_url(_rgb8(spec),700)}


# ---------------------------------------------------------------
# Tools that work like Crop: pick an option on the wheel, see a live preview, then Apply or Cancel
# Each function gets (image, option, amount, scale) and returns (new image, short explanation).
# "scale" = preview size / full size, so radii look the same in the small preview as in the final image.
# ---------------------------------------------------------------
CH = ("Red", "Green", "Blue")


def otsu_threshold(gray):
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total, sum_all = hist.sum(), (np.arange(256) * hist).sum()
    wb = sum_b = best = 0.0
    th = 0
    for t in range(256):
        wb += hist[t]
        if wb == 0:
            continue
        wf = total - wb
        if wf == 0:
            break
        sum_b += t * hist[t]
        var = wb * wf * (sum_b / wb - (sum_all - sum_b) / wf) ** 2
        if var > best:
            best, th = var, t
    return th


def t_grayscale(img, opt, amt, s):
    rgb = img.convert("RGB")
    if opt == "Luminance":
        return ImageOps.grayscale(rgb).convert("RGB"), "Gray = 0.299 R + 0.587 G + 0.114 B"
    a = np.asarray(rgb, dtype=np.float32)
    if opt == "Average":
        g, info = a.mean(axis=2), "Gray = (R + G + B) / 3"
    elif opt == "Lightness":
        g, info = (a.max(axis=2) + a.min(axis=2)) / 2, "Gray = (max + min) / 2"
    else:
        g, info = a[:, :, CH.index(opt)], f"Gray = the {opt} channel"
    return Image.fromarray(np.repeat(g[:, :, None], 3, axis=2).astype(np.uint8)), info


def t_threshold(img, opt, amt, s):
    g = ImageOps.grayscale(img.convert("RGB"))
    gray = np.asarray(g, dtype=np.uint8)
    if opt == "Manual":
        th = int(amt)
        mask, info = gray > th, f"Threshold = {th}"
    elif opt.startswith("Otsu"):
        th = otsu_threshold(gray)
        mask, info = gray > th, f"Otsu's automatic threshold = {th}"
    else:
        radius = max(1, int(round(int(amt) * s / 2)))
        local = np.asarray(g.filter(ImageFilter.BoxBlur(radius)), dtype=np.float32)
        mask, info = gray > (local - 5), f"Compared with the local average (window {int(amt)} px)"
    return Image.fromarray((mask * 255).astype(np.uint8)).convert("RGB"), info


def t_negative(img, opt, amt, s):
    rgb = img.convert("RGB")
    if opt == "All":
        return ImageOps.invert(rgb), "Every channel: 255 - value"
    if opt == "Solarize":
        return ImageOps.solarize(rgb, int(amt)), f"Pixels brighter than {int(amt)} are inverted"
    a = np.asarray(rgb).copy()
    a[:, :, CH.index(opt)] = 255 - a[:, :, CH.index(opt)]
    return Image.fromarray(a), f"Only the {opt} channel is inverted"


def t_contrast(img, opt, amt, s):
    rgb = img.convert("RGB")
    if opt == "Min-Max":
        return ImageOps.autocontrast(rgb), "Darkest pixel -> 0, brightest -> 255"
    if opt == "Percentile":
        return ImageOps.autocontrast(rgb, cutoff=float(amt)), f"Ignores the darkest and brightest {float(amt):g}%"
    return ImageOps.equalize(rgb), "Histogram equalization (flatter histogram)"


def t_channels(img, opt, amt, s):
    a = np.asarray(img.convert("RGB"))
    i = CH.index(opt.split()[0])
    if opt.endswith("(gray)"):
        g = a[:, :, i]
        return Image.fromarray(np.stack([g, g, g], axis=2)), f"The {CH[i]} channel shown as gray levels"
    out = np.zeros_like(a)
    out[:, :, i] = a[:, :, i]
    return Image.fromarray(out), f"Only the {CH[i]} channel is kept"


# RGB Levels: input black/white points, midtone gamma, output black/white, per channel
def _level_lut(p):
    ib, iw = float(p.get("in_black", 0)), float(p.get("in_white", 255))
    ob, ow = float(p.get("out_black", 0)), float(p.get("out_white", 255))
    gamma = max(0.1, float(p.get("gamma", 1.0)))
    iw = max(iw, ib + 1)                                   # white point must sit above black point
    x = np.clip((np.arange(256, dtype=np.float32) - ib) / (iw - ib), 0, 1)
    x = x ** (1.0 / gamma)                                 # gamma > 1 brightens the midtones
    return np.clip(ob + x * (ow - ob), 0, 255).astype(np.uint8)


def t_levels(img, opt, amt, s):
    a = np.asarray(img.convert("RGB"))
    p = amt if isinstance(amt, dict) else {}
    lut = _level_lut(p)
    out = a.copy()
    for c in {"Red": [0], "Green": [1], "Blue": [2], "RGB": [0, 1, 2]}[opt]:
        out[:, :, c] = lut[a[:, :, c]]
    return Image.fromarray(out), (f"Levels on {opt}: input {p.get('in_black', 0):g}-{p.get('in_white', 255):g}, "
                                  f"midtone {p.get('gamma', 1.0):.2f}, output {p.get('out_black', 0):g}-{p.get('out_white', 255):g}")


# Colour Mix: hue, saturation and luminance changes for pixels near one colour (centre/width in hue degrees)
def _hue_weight(h, centre, width):
    if width <= 0:
        return np.zeros_like(h)
    d = np.abs(h - centre)
    d = np.minimum(d, 360 - d)                            # hue is a circle
    return np.clip(1 - d / width, 0, 1)


def _lift(x, k, w, top):
    # k > 0 moves x toward top, k < 0 moves x toward 0; w is how strongly each pixel is affected
    return np.where(k >= 0, (top - x) * k * w, x * k * w)


def t_colour(img, opt, amt, s):
    # amt = {"bands": [{name, centre, width, skin, hue, sat, lum}, ...]}; each value is -100..+100
    bands = amt.get("bands", []) if isinstance(amt, dict) else []
    rgb = img.convert("RGB")
    active = []
    for band in bands:
        vals = [max(-100.0, min(100.0, float(band.get(k, 0)))) for k in ("hue", "sat", "lum")]
        if any(vals):
            active.append((band, vals))
    if not active:
        return rgb, "No change"
    hsv = np.asarray(rgb.convert("HSV")).astype(np.float32)
    h0 = hsv[:, :, 0] * 360 / 255
    sat0 = hsv[:, :, 1] / 255
    h = h0.copy()
    sat = sat0.copy()
    val = hsv[:, :, 2].copy()
    names, touched = [], False
    for band, (hk, sk, lk) in active:
        if band.get("skin"):                                  # skin: warm hue, medium saturation
            w = _hue_weight(h0, 25, 30) * np.clip((sat0 - 0.10) / 0.08, 0, 1) * np.clip((0.80 - sat0) / 0.10, 0, 1)
        else:
            w = _hue_weight(h0, float(band.get("centre", 0)), float(band.get("width", 0))) * np.clip((sat0 - 0.06) / 0.08, 0, 1)
        if not np.any(w > 0):
            continue
        touched = True
        names.append(str(band.get("name", "colour")))
        h = (h + w * hk / 100 * 30) % 360                     # hue: up to 30 degrees
        sat = np.clip(sat + _lift(sat, sk / 100, w, 1.0), 0, 1)
        val = np.clip(val + _lift(val, lk / 100, w, 255.0), 0, 255)
    if not touched:
        return rgb, "No pixels of the chosen colours in this picture"
    out = Image.merge("HSV", [Image.fromarray(np.clip(c, 0, 255).astype(np.uint8))
                              for c in (h * 255 / 360, sat * 255, val)])
    return out.convert("RGB"), "Colour mix on " + ", ".join(names)


def t_rotate(img, opt, amt, s):
    if opt == "Left 90":
        return img.rotate(90, expand=True), "90 degrees counter-clockwise"
    if opt == "Right 90":
        return img.rotate(-90, expand=True), "90 degrees clockwise"
    if opt == "180":
        return img.rotate(180), "180 degrees"
    ang = float(amt)
    return img.rotate(-ang, expand=True, resample=Image.Resampling.BICUBIC, fillcolor=(0, 0, 0)), \
        f"{ang:g} degrees clockwise (corners filled black)"


def t_flip(img, opt, amt, s):
    if opt == "Horizontal":
        return ImageOps.mirror(img), "Left <-> right"
    if opt == "Vertical":
        return ImageOps.flip(img), "Top <-> bottom"
    return ImageOps.flip(ImageOps.mirror(img)), "Both directions"


def t_looks(img, opt, amt, s):
    rgb = img.convert("RGB")
    look_img = apply_look(rgb, opt)
    k = max(0.0, min(1.0, float(amt) / 100))
    return (look_img if k >= 1 else Image.blend(rgb, look_img, k)), f"{opt} look at {int(amt)}% strength"


def t_sharpen(img, opt, amt, s):
    rgb = img.convert("RGB")
    if opt == "Unsharp mask":
        return rgb.filter(ImageFilter.UnsharpMask(radius=max(0.3, 2 * s), percent=int(amt), threshold=3)), \
            f"Unsharp mask, amount {int(amt)}%"
    if opt == "Edge enhance":
        return rgb.filter(ImageFilter.EDGE_ENHANCE_MORE), "Edge-enhance kernel"
    return rgb.filter(ImageFilter.DETAIL), "Detail kernel"


def t_blur(img, opt, amt, s):
    rgb = img.convert("RGB")
    if opt == "Gaussian":
        return rgb.filter(ImageFilter.GaussianBlur(max(0.1, float(amt) * s))), f"Gaussian blur, radius {int(amt)} px"
    if opt == "Box":
        return rgb.filter(ImageFilter.BoxBlur(max(0.1, float(amt) * s))), f"Box blur, radius {int(amt)} px"
    size = 2 * int(amt) + 1
    return rgb.filter(ImageFilter.MedianFilter(size)), f"Median filter {size} x {size} (removes salt-and-pepper noise)"


def t_vignette(img, opt, amt, s):
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    h, w = arr.shape[:2]
    yy, xx = np.ogrid[-1:1:complex(h), -1:1:complex(w)]
    d = xx * xx + yy * yy
    k = float(amt) / 100
    mask = np.clip(1 - d * k, 0.2, 1) if opt == "Dark" else 1 + d * k * 0.6
    return Image.fromarray(np.clip(arr * mask[:, :, None], 0, 255).astype(np.uint8)), f"{opt} edges, strength {int(amt)}%"


# ---- colour grading: looks that tint shadows and highlights, bend contrast and colour ----
GRADES = {                     # sh/hi = colour added to the shadows / highlights (0..1), con = contrast, sat = colour, fade = lifted blacks
    "Teal-Orange": dict(sh=(-0.05, 0.05, 0.09), hi=(0.11, 0.04, -0.09), con=1.12, sat=1.12, fade=0.0),
    "Golden":      dict(sh=(0.07, 0.03, -0.06), hi=(0.17, 0.09, -0.15), con=1.06, sat=1.2, fade=0.02),
    "Cold Blue":   dict(sh=(-0.06, 0.0, 0.12), hi=(-0.06, 0.03, 0.11), con=1.08, sat=0.92, fade=0.0),
    "Matte":       dict(sh=(0.03, 0.02, 0.04), hi=(0.0, 0.0, -0.01), con=0.94, sat=0.88, fade=0.14),
}
GRADE_NAMES = ["Teal-Orange", "Golden", "Cold Blue", "Bleach", "Matte", "Sepia", "Cross", "Noir"]


def _lum(a):
    return (0.299 * a[:, :, 0] + 0.587 * a[:, :, 1] + 0.114 * a[:, :, 2])[:, :, None]


def apply_grade(img, name):
    a = np.asarray(img.convert("RGB"), dtype=np.float32) / 255.0
    y = _lum(a)
    if name == "Sepia":
        m = np.array([[0.393, 0.769, 0.189], [0.349, 0.686, 0.168], [0.272, 0.534, 0.131]], dtype=np.float32)
        out = a @ m.T
    elif name == "Bleach":                                   # bleach bypass: half the colour, harder contrast
        out = (a * 0.45 + y * 0.55 - 0.5) * 1.4 + 0.5
    elif name == "Cross":                                    # cross process: each channel gets its own curve
        r = (a[:, :, 0] - 0.5) * 1.3 + 0.52
        g = (a[:, :, 1] - 0.5) * 1.08 + 0.5
        b = a[:, :, 2] * 0.78 + 0.12
        out = np.stack([r, g, b], axis=2)
        gray = _lum(out)
        out = gray + (out - gray) * 1.2
    elif name == "Noir":                                     # high-contrast black and white with cool shadows
        out = np.repeat((y - 0.45) * 1.5 + 0.45, 3, axis=2)
        out[:, :, 2] += (1 - y[:, :, 0]) * 0.05
    elif name in GRADES:
        g = GRADES[name]
        out = a + ((1 - y) ** 2) * np.array(g["sh"], np.float32) + (y ** 2) * np.array(g["hi"], np.float32)
        out = (out - 0.5) * g["con"] + 0.5
        gray = _lum(out)
        out = gray + (out - gray) * g["sat"]
        out = out * (1 - g["fade"]) + g["fade"] * 0.12
    else:
        raise ValueError(f"Unknown grade: {name}")
    return Image.fromarray((np.clip(out, 0, 1) * 255).astype(np.uint8))


def t_grading(img, opt, amt, s):
    rgb = img.convert("RGB")
    graded = apply_grade(rgb, opt)
    k = max(0.0, min(1.0, float(amt) / 100))
    return (graded if k >= 1 else Image.blend(rgb, graded, k)), f"{opt} grade at {int(amt)}% strength"


TOOL_FUNCS = {"grayscale": t_grayscale, "threshold": t_threshold, "negative": t_negative, "contrast": t_contrast,
              "channels": t_channels, "levels": t_levels, "colour": t_colour, "rotate": t_rotate, "flip": t_flip, "looks": t_looks, "grading": t_grading,
              "sharpen": t_sharpen, "blur": t_blur, "vignette": t_vignette}
TOOL_NAMES = {"grayscale": "Grayscale", "threshold": "Black & White", "negative": "Negative", "contrast": "Contrast Stretch",
              "channels": "RGB Channels", "levels": "RGB Levels", "colour": "Colour Mix", "rotate": "Rotate", "flip": "Flip", "looks": "Looks", "grading": "Color Grading",
              "sharpen": "Sharpen", "blur": "Blur", "vignette": "Vignette"}


def run_tool(img, tool, opt, amt, full):
    s = img.width / full[0]
    if tool not in TOOL_FUNCS:
        raise ValueError(f"Unknown tool: {tool}")
    return TOOL_FUNCS[tool](img, opt, amt, s)


@eel.expose
def tool_preview(tool, opt, amt=0):
    if S["small"] is None:
        return NO_IMAGE
    try:
        out, info = run_tool(S["small"], tool, opt, amt, S["proc"].size)
        return {"preview": to_url(out), "info": info}
    except Exception as e:
        return {"error": str(e)}


@eel.expose
@needs_image
def tool_apply(tool, opt, amt=0):
    try:
        out, _ = run_tool(S["proc"], tool, opt, amt, S["proc"].size)
    except Exception as e:
        return {"error": str(e)}
    return commit(out, f"{TOOL_NAMES.get(tool, tool)} ({opt})")


@eel.expose
def tool_thumbs(tool, options):
    """A small picture of what every option of a tool does to the open image.
    options = [[option name, slider value], ...]; returns one data URL (or None) per option."""
    if S["small"] is None:
        return NO_IMAGE
    base = ImageOps.fit(S["small"].convert("RGB"), (96, 96), Image.Resampling.LANCZOS)
    urls = []
    for opt, amt in options:
        try:
            out, _ = run_tool(base, tool, opt, amt, base.size)      # base.size as "full size": radii are not scaled down
            urls.append(to_url(ImageOps.fit(out.convert("RGB"), (96, 96), Image.Resampling.LANCZOS), 96))
        except Exception:
            urls.append(None)
    return {"thumbs": urls}


# ---------------------------------------------------------------
# Resize: By Size / As Percentage / Social Media, and export with a maximum file size
# ---------------------------------------------------------------
def resize_image(img, p):
    """p = {"mode": "size" | "percent" | "social", ...}  ->  (resized image, short explanation)"""
    w0, h0 = img.size
    mode = p.get("mode", "size")
    fit = "fill"
    if mode == "percent":
        pw = float(p.get("pw") or 100)
        ph = float(p.get("ph") or pw)
        w, h = round(w0 * pw / 100), round(h0 * ph / 100)
    elif mode == "social":
        w, h, fit = int(p["w"]), int(p["h"]), p.get("fit", "fill")
    else:
        w = int(round(float(p.get("w") or 0)))
        h = int(round(float(p.get("h") or 0)))
        if not w and not h:
            raise ValueError("Enter a width or a height")
        if p.get("lock", True):                         # keep the picture's shape
            if not h:
                h = round(h0 * w / w0)
            elif not w:
                w = round(w0 * h / h0)
        else:
            w, h = w or w0, h or h0
    if w < 1 or h < 1:
        raise ValueError("The size must be at least 1 px")
    if w * h > MAX_PIXELS:
        raise ValueError("The resized image would be too large (limit: 80 megapixels)")
    rgb = img.convert("RGB")
    lanczos = Image.Resampling.LANCZOS
    if mode == "social" and fit == "fill":
        out = ImageOps.fit(rgb, (w, h), lanczos)                      # crop the edges so the picture fills the frame
    elif mode == "social" and fit == "fit":
        inner = ImageOps.contain(rgb, (w, h), lanczos)                # whole picture, white bars where needed
        out = Image.new("RGB", (w, h), (255, 255, 255))
        out.paste(inner, ((w - inner.width) // 2, (h - inner.height) // 2))
    else:
        out = rgb.resize((w, h), lanczos)
    return out, f"{w0} x {h0} -> {w} x {h} px"


def fit_to_size(img, max_bytes, meta=None):
    """JPEG data no bigger than max_bytes: use the best quality that fits, and shrink the picture only if even a low quality is too big."""
    flat = flat_rgb(img)
    scale = 1.0
    while True:
        cur = flat if scale == 1.0 else flat.resize((max(1, round(flat.width * scale)), max(1, round(flat.height * scale))), Image.Resampling.LANCZOS)
        lo, hi, best = 10, 95, None
        while lo <= hi:
            q = (lo + hi) // 2
            buf = io.BytesIO()
            cur.save(buf, "JPEG", quality=q, optimize=True, **save_extras(meta, cur.size))
            if buf.tell() <= max_bytes:
                best, lo = (buf.getvalue(), q), q + 1
            else:
                hi = q - 1
        if best:
            return best[0], best[1], cur.size
        scale *= 0.85
        if min(flat.width, flat.height) * scale < 16:
            raise ValueError("The file cannot be made that small")


def _meta_with_dpi(p):
    """Copy of the saved-file metadata with the DPI chosen in the Resize panel (if any)."""
    meta = dict(S["meta"] or {})
    if p.get("dpi"):
        meta["dpi"] = (float(p["dpi"]), float(p["dpi"]))
    return meta


@eel.expose
@needs_image
def resize_apply(p):
    try:
        out, info = resize_image(S["proc"], p)
    except Exception as e:
        return {"error": str(e)}
    S["meta"] = _meta_with_dpi(p)                    # a size typed in cm / inches keeps its DPI
    return commit(out, f"Resize ({info})")


@eel.expose
def resize_export(p, target_kb=None):
    """Save a resized copy as a file. The picture in the editor is not changed.
    With a target file size the copy is always a JPG that is no bigger than the target."""
    if S["proc"] is None:
        return NO_IMAGE
    try:
        out, info = resize_image(S["proc"], p)
    except Exception as e:
        return {"error": str(e)}
    meta = _meta_with_dpi(p)
    if target_kb:
        path = dialog(filedialog.asksaveasfilename, defaultextension=".jpg", initialfile="resized.jpg",
                      filetypes=[("JPEG image", "*.jpg")])
        if not path:
            return {"cancelled": True}
        if not path.lower().endswith((".jpg", ".jpeg")):
            path = os.path.splitext(path)[0] + ".jpg"
        try:
            data, q, size = fit_to_size(out, int(float(target_kb) * 1024), meta)
            with open(path, "wb") as f:
                f.write(data)
        except Exception as e:
            return {"error": str(e)}
        note = "" if size == out.size else f", shrunk to {size[0]} x {size[1]} px to fit"
        return {"status": f"Saved: {path} (JPG, {len(data) / 1024:.0f} KB, quality {q}{note})"}
    path = ask_save_path("Save resized copy", f"{S['name']}-resized")
    if not path:
        return {"cancelled": True}
    try:
        fmt = write_image(out, path, meta=meta)
        return {"status": f"Saved: {path} ({fmt}, {os.path.getsize(path) / 1024:.0f} KB, {out.width} x {out.height} px)"}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------
# Format conversion
# ---------------------------------------------------------------
@eel.expose
def convert_current(fmt, quality=90):
    """Save the image that is open in the editor in another format (the editor's image is not changed)."""
    if S["proc"] is None:
        return NO_IMAGE
    if fmt not in FORMATS:
        return {"error": f"Unknown format: {fmt}"}
    if fmt == "HEIC" and not HEIC_OK:
        return {"error": HEIC_MISSING}
    ext = FORMATS[fmt]
    path = dialog(filedialog.asksaveasfilename, defaultextension=ext, initialfile=f"{S['name']}{ext}",
                  filetypes=[(f"{fmt} image", "*" + ext)])
    if not path:
        return {"cancelled": True}
    if EXT_TO_FMT.get(os.path.splitext(path)[1].lower()) != fmt:
        path = os.path.splitext(path)[0] + ext
    try:
        write_image(S["proc"], path, fmt, quality, meta=S["meta"])
        return {"status": f"Saved: {path} ({fmt}, {os.path.getsize(path) / 1024:.0f} KB)"}
    except Exception as e:
        return {"error": str(e)}


@eel.expose
def convert_in_editor(fmt, quality=90):
    """Converts the picture in the editor to another format as an editing step (undo with Ctrl+Z). Nothing is saved to disk."""
    if S["proc"] is None:
        return NO_IMAGE
    if fmt not in FORMATS:
        return {"error": f"Unknown format: {fmt}"}
    if fmt == "HEIC" and not HEIC_OK:
        return {"error": HEIC_MISSING}
    fd, tmp = tempfile.mkstemp(suffix=FORMATS[fmt])
    os.close(fd)
    try:
        write_image(S["proc"], tmp, fmt, quality)          # same encoder as Save, so the result shows the real format effect
        with Image.open(tmp) as im:
            im.load()
            if "transparency" in im.info or im.mode in ("RGBA", "LA"):
                rgba = im.convert("RGBA")
                new = Image.new("RGB", rgba.size, (255, 255, 255))   # the editor works on plain RGB; transparent areas become white
                new.paste(rgba, mask=rgba.split()[-1])
            else:
                new = im.convert("RGB")
            new = new.copy()
    except Exception as e:
        return {"error": str(e)}
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    S["fmt"] = fmt
    return commit(new, f"Convert to {fmt} (quality {int(quality)})")


# ---------------------------------------------------------------
WINDOW_SIZE = (1450, 850)


if __name__ == "__main__":
    try:
        eel.start("index.html", size=WINDOW_SIZE)
    except EnvironmentError:         # Chrome not found: use Edge
        eel.start("index.html", size=WINDOW_SIZE, mode="edge")
