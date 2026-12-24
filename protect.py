"""Protect from AI editing (PhotoGuard encoder attack).

Adds a small change to the picture that is hard to see. The change is chosen so that the
image encoder of Stable Diffusion sees a flat grey picture instead of the real one, which
makes AI edits of the picture come out wrong.

Method: PhotoGuard, Salman et al. 2023, https://arxiv.org/abs/2302.06588 (MIT licence, see
protect_LICENSE_photoguard.txt). Only the encoder attack is implemented here.

Limits: the protection is not guaranteed. It is tuned for Stable Diffusion 1.x VAE encoders,
it may weaken after resizing, JPEG compression or screenshots, and it may not work on other models.
"""
import numpy as np
from PIL import Image

PROTECT_VAE = "stabilityai/sd-vae-ft-mse"   # VAE used by Stable Diffusion 1.x models


def _to_tensor(img, device):
    """PIL RGB -> torch tensor in [-1, 1], size rounded down to a multiple of 8."""
    import torch
    w, h = img.size
    w, h = max(8, w - w % 8), max(8, h - h % 8)
    arr = np.asarray(img.convert("RGB").resize((w, h), Image.LANCZOS)).astype(np.float32) / 127.5 - 1.0
    return torch.from_numpy(arr.transpose(2, 0, 1)[None]).to(device)


def apply_delta(orig, delta_small, size):
    """Adds a perturbation computed at a small size onto the full-size picture.
    delta_small: float array H x W x 3 in [-1, 1] units. Returns a PIL RGB image."""
    W, H = size
    base = np.asarray(orig.convert("RGB")).astype(np.float32) / 127.5 - 1.0
    up = np.stack([
        np.asarray(Image.fromarray(delta_small[..., c].astype(np.float32), mode="F").resize((W, H), Image.BILINEAR))
        for c in range(3)], axis=-1)
    out = np.clip(base + up, -1.0, 1.0)
    return Image.fromarray(((out + 1.0) * 127.5).round().astype(np.uint8))


def protect_image(img, strength=0.06, iters=40, max_side=512, progress=None):
    """Returns a protected copy of img. strength: how far each pixel may move (0.03 light, 0.06 medium, 0.12 strong)."""
    import torch
    from diffusers import AutoencoderKL

    device = "cuda" if torch.cuda.is_available() else "cpu"
    orig = img.convert("RGB")
    W, H = orig.size
    k = min(1.0, max_side / max(W, H))
    small = orig.resize((max(8, round(W * k)), max(8, round(H * k))), Image.LANCZOS)

    vae = AutoencoderKL.from_pretrained(PROTECT_VAE).to(device).eval()
    for p in vae.parameters():
        p.requires_grad_(False)

    X = _to_tensor(small, device)
    with torch.no_grad():                                   # target: what a flat grey picture looks like to the encoder
        target = vae.encode(_to_tensor(Image.new("RGB", small.size, (128, 128, 128)), device)).latent_dist.mean

    step = strength / 4
    X_adv = (X + (torch.rand_like(X) * 2 * strength - strength)).clamp(-1, 1)
    for i in range(iters):
        X_adv.requires_grad_(True)
        loss = (vae.encode(X_adv).latent_dist.mean - target).norm()
        grad, = torch.autograd.grad(loss, [X_adv])
        X_adv = X_adv.detach() - grad.sign() * step
        X_adv = torch.minimum(torch.maximum(X_adv, X - strength), X + strength).clamp(-1, 1)
        if progress:
            progress(i + 1, iters)
        elif (i + 1) % 10 == 0 or i + 1 == iters:
            print(f"Protect from AI: step {i + 1} of {iters}", flush=True)

    delta = (X_adv - X)[0].detach().cpu().numpy().transpose(1, 2, 0)
    return apply_delta(orig, delta, (W, H))
