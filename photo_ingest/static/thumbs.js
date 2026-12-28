// Lazy thumbnails: a tile gets a small canvas while it is near the screen and loses it when far away.
const LANES = 4;
const SIDE = 320;

export class Thumbs {
  #session;
  #tiles = new Map();
  #queue = new Set();
  #active = 0;
  #observer;

  constructor(session) {
    this.#session = session;
    this.#observer = new IntersectionObserver((entries) => {
      for (const { target, isIntersecting } of entries) {
        const tile = this.#tiles.get(target);
        if (!tile) continue;
        tile.near = isIntersecting;
        if (isIntersecting) this.#queue.add(target);
        else this.#drop(target, tile);
      }
      this.#pump();
    }, { rootMargin: "900px 0px" });
  }

  observe(element, file) {
    this.#tiles.set(element, { file, near: false, canvas: null, loading: false, failed: false });
    this.#observer.observe(element);
  }

  close() {
    this.#observer.disconnect();
    for (const [element, tile] of this.#tiles) {
      tile.near = false;
      this.#drop(element, tile);
    }
    this.#tiles.clear();
  }

  #drop(element, tile) {
    this.#queue.delete(element);
    if (!tile.canvas) return;
    tile.canvas.width = 0;
    tile.canvas.remove();
    tile.canvas = null;
    element.classList.remove("has-image");
  }

  #pump() {
    for (const element of this.#queue) {
      if (this.#active >= LANES) return;
      this.#queue.delete(element);
      const tile = this.#tiles.get(element);
      if (!tile || tile.canvas || tile.loading || tile.failed || !tile.near) continue;
      this.#load(element, tile);
    }
  }

  async #load(element, tile) {
    tile.loading = true;
    this.#active++;
    let url = null;
    try {
      url = this.#session.previewUrl(tile.file);
      if (!url) {
        tile.failed = true;
        return;
      }
      const img = new Image();
      img.src = url;
      await img.decode();
      if (!tile.near) return;
      const scale = Math.min(1, SIDE / Math.min(img.naturalWidth, img.naturalHeight));
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(img.naturalWidth * scale);
      canvas.height = Math.round(img.naturalHeight * scale);
      canvas.setAttribute("aria-hidden", "true");
      // a JPG file is drawn upright from its own EXIF; a preview cut out of a RAW file is not
      if (!/\.jpe?g$/i.test(tile.file.name)) canvas.className = `o${tile.file.orientation}`;
      canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
      element.prepend(canvas);
      element.classList.add("has-image");
      tile.canvas = canvas;
    } catch {
      // the name and type underneath stay
      tile.failed = true;
    } finally {
      if (url) URL.revokeObjectURL(url);
      tile.loading = false;
      this.#active--;
      if (tile.near && !tile.canvas && !tile.failed) this.#queue.add(element);
      this.#pump();
    }
  }
}
