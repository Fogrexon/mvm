/*
 * Ambient background: a restrained starfield on a device-pixel-ratio aware
 * canvas. Pauses when the tab is hidden and renders a single static frame when
 * the user prefers reduced motion.
 */

const PALETTE = [
  [158, 190, 255],
  [94, 231, 255],
  [139, 123, 255],
  [255, 160, 225],
];

export function startBackground() {
  const canvas = document.getElementById("bg-canvas");
  if (!canvas || !canvas.getContext) return () => {};

  const context = canvas.getContext("2d", { alpha: true });
  if (!context) return () => {};

  const reduceQuery =
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)");
  let reduced = Boolean(reduceQuery && reduceQuery.matches);

  let width = 0;
  let height = 0;
  let stars = [];
  let frame = 0;
  let lastTime = 0;
  let running = true;

  function seed() {
    const target = Math.min(160, Math.max(36, Math.round((width * height) / 17000)));
    stars = Array.from({ length: target }, (_, index) => {
      const large = index % 17 === 0;
      const color = PALETTE[Math.floor(Math.random() * PALETTE.length)];
      return {
        x: Math.random() * width,
        y: Math.random() * height,
        radius: large ? Math.random() * 1.6 + 1.4 : Math.random() * 1.1 + 0.25,
        baseAlpha: large ? 0.5 : Math.random() * 0.42 + 0.1,
        vx: (Math.random() - 0.5) * 0.035,
        vy: -(Math.random() * 0.055 + 0.008),
        phase: Math.random() * Math.PI * 2,
        speed: 0.4 + Math.random() * 0.9,
        color,
        large,
      };
    });
  }

  function resize() {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.max(1, Math.round(width * dpr));
    canvas.height = Math.max(1, Math.round(height * dpr));
    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    seed();
    render(0);
    if (!reduced && running) schedule();
  }

  function render(time) {
    context.clearRect(0, 0, width, height);
    const seconds = time / 1000;
    for (const star of stars) {
      if (!reduced) {
        star.x += star.vx;
        star.y += star.vy;
        if (star.y < -6) {
          star.y = height + 6;
          star.x = Math.random() * width;
        }
        if (star.x < -6) star.x = width + 6;
        if (star.x > width + 6) star.x = -6;
      }
      const twinkle = reduced ? 1 : 0.62 + 0.38 * Math.sin(seconds * star.speed + star.phase);
      const alpha = Math.max(0, Math.min(1, star.baseAlpha * twinkle));
      const [r, g, b] = star.color;
      context.beginPath();
      context.arc(star.x, star.y, star.radius, 0, Math.PI * 2);
      context.fillStyle = `rgba(${r}, ${g}, ${b}, ${alpha})`;
      context.fill();
      if (star.large) {
        context.beginPath();
        context.arc(star.x, star.y, star.radius * 4.5, 0, Math.PI * 2);
        context.fillStyle = `rgba(${r}, ${g}, ${b}, ${alpha * 0.07})`;
        context.fill();
      }
    }
  }

  function schedule() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(loop);
  }

  function loop(time) {
    if (!running) return;
    // Cap to ~30fps: the drift is slow, this keeps idle CPU negligible.
    if (time - lastTime < 33) {
      frame = requestAnimationFrame(loop);
      return;
    }
    lastTime = time;
    render(time);
    frame = requestAnimationFrame(loop);
  }

  function onResize() {
    resize();
  }

  function onVisibility() {
    if (document.hidden) {
      running = false;
      cancelAnimationFrame(frame);
    } else {
      running = true;
      if (!reduced) schedule();
    }
  }

  function onMotionChange(event) {
    reduced = event.matches;
    if (reduced) {
      cancelAnimationFrame(frame);
      render(0);
    } else if (running && !document.hidden) {
      schedule();
    }
  }

  window.addEventListener("resize", onResize, { passive: true });
  document.addEventListener("visibilitychange", onVisibility);
  if (reduceQuery && reduceQuery.addEventListener) {
    reduceQuery.addEventListener("change", onMotionChange);
  }

  resize();
  if (!reduced) schedule();

  return function stopBackground() {
    running = false;
    cancelAnimationFrame(frame);
    window.removeEventListener("resize", onResize);
    document.removeEventListener("visibilitychange", onVisibility);
    if (reduceQuery && reduceQuery.removeEventListener) {
      reduceQuery.removeEventListener("change", onMotionChange);
    }
  };
}
