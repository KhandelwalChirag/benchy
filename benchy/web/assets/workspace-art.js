export function mountWorkspaceArt(host) {
  const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
  let active = true;
  let dispose = () => {};
  Promise.all([import("./vendor/three.module.min.js"), import("./vendor/gsap-core.js")])
    .then(([THREE, { default: gsap }]) => {
      if (active && host.isConnected) dispose = buildScene(host, THREE, gsap, preference);
    })
    .catch(() => {}); // Leave the static illustration in place when WebGL is unavailable.
  return () => {
    active = false;
    dispose();
  };
}

function buildScene(host, THREE, gsap, preference) {
  const canvas = document.createElement("canvas");
  canvas.setAttribute("aria-hidden", "true");
  const context = canvas.getContext("webgl2", { alpha: true, antialias: true });
  if (!context || !gsap) return () => {};
  const renderer = new THREE.WebGLRenderer({ canvas, context, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
  renderer.setClearColor(0x000000, 0);
  const scene = new THREE.Scene();
  const camera = new THREE.OrthographicCamera();
  camera.position.set(3.2, 3.0, 10);
  camera.lookAt(0, 0, 0);
  const drawing = new THREE.Group();
  scene.add(drawing);
  const resources = [];
  const track = (resource) => { resources.push(resource); return resource; };
  const stroke = (color, opacity) => track(new THREE.LineBasicMaterial({
    color, transparent: true, opacity, depthWrite: false,
  }));
  const secondary = stroke(0x8f958e, 0.38);
  const faint = stroke(0x777e76, 0.23);
  const trace = stroke(0xb6beb0, 0.60);
  const evidence = stroke(0xb5e4bd, 0.88);
  const vector = (p) => new THREE.Vector3(...p);
  const line = (points, material, parent = drawing, segments = false) => {
    const shape = track(new THREE.BufferGeometry().setFromPoints(points.map(vector)));
    const object = segments ? new THREE.LineSegments(shape, material) : new THREE.Line(shape, material);
    parent.add(object);
    return object;
  };
  const segment = (a, b, material, parent = drawing) => line([a, b], material, parent);
  const group = (parent = drawing) => {
    const object = new THREE.Group();
    parent.add(object);
    return object;
  };

  // Open measurement planes, with a fine second edge and short calibration ticks.
  const gates = [-1.20, -0.12, 0.96].map((x) => {
    const gate = group();
    gate.position.set(x, 0, 0);
    gate.rotation.set(0, -0.58, -0.11);
    const w = 0.34, h = 0.79, d = 0.055;
    const corners = (z) => [[-w, -h, z], [w, -h, z], [w, h, z], [-w, h, z], [-w, -h, z]];
    const outline = stroke(0xc3c4b9, 0.68);
    line(corners(0), outline, gate);
    line(corners(-d), faint, gate);
    for (const [cx, cy] of [[-w, -h], [w, -h], [w, h], [-w, h]]) {
      segment([cx, cy, 0], [cx, cy, -d], secondary, gate);
    }
    const ticks = [];
    for (let j = 1; j < 12; j++) {
      const y = -h + j * 2 * h / 12;
      const length = j % 3 === 0 ? 0.075 : 0.037;
      ticks.push([-w, y, 0], [-w + length, y, 0], [w, y, 0], [w - length, y, 0]);
    }
    line(ticks, secondary, gate, true);
    return { gate, outline };
  });

  // Each branch follows an orthogonal route through all three planes.
  const ys = [-0.48, 0, 0.48];
  const zs = [0.13, 0, -0.13];
  const routes = ys.map((y, i) => [
    [-2.66, 0, 0], [-2.23 + i * 0.035, 0, 0],
    [-2.23 + i * 0.035, y, 0], [-1.78, y, 0],
    [-1.78, y, zs[i]], [1.53, y, zs[i]],
    [1.73, y, zs[i]], [1.73, y, 0], [1.98, y, 0],
    [1.98, 0, 0], [2.28, 0, 0],
  ]);
  routes.forEach((route, i) => {
    line(route, trace);
    const y = ys[i] + 0.035;
    line([[-1.74, y, zs[i]], [1.55, y, zs[i]]], faint);
    // Small junction marks identify the entrance and exit of each channel.
    for (const x of [-1.78, 1.73]) {
      const cy = ys[i], cz = x < 0 ? zs[i] : 0;
      line([[x - 0.045, cy, cz], [x, cy + 0.045, cz], [x + 0.045, cy, cz],
        [x, cy - 0.045, cz], [x - 0.045, cy, cz]], secondary);
    }
  });

  // A restrained, open verification mark closes the signal path.
  const seal = group();
  seal.position.set(2.48, 0, 0);
  seal.rotation.y = -0.18;
  const polygon = (radius, z) => Array.from({ length: 9 }, (_, i) => {
    const a = Math.PI / 8 + i * Math.PI / 4;
    return [Math.cos(a) * radius, Math.sin(a) * radius, z];
  });
  line(polygon(0.235, 0), evidence, seal);
  line(polygon(0.282, -0.025), secondary, seal);
  line([[-0.108, 0.005, 0.01], [-0.025, -0.075, 0.01], [0.115, 0.092, 0.01]], evidence, seal);

  // A soft, local light stays attached to each moving signal.
  const textureCanvas = document.createElement("canvas");
  textureCanvas.width = textureCanvas.height = 64;
  const paint = textureCanvas.getContext("2d");
  const gradient = paint.createRadialGradient(32, 32, 0, 32, 32, 32);
  gradient.addColorStop(0, "rgba(255,255,255,0.85)");
  gradient.addColorStop(0.16, "rgba(255,255,255,0.42)");
  gradient.addColorStop(0.48, "rgba(255,255,255,0.12)");
  gradient.addColorStop(1, "rgba(255,255,255,0)");
  paint.fillStyle = gradient;
  paint.fillRect(0, 0, 64, 64);
  const glowMap = track(new THREE.CanvasTexture(textureCanvas));
  const tones = {
    active: 0xa9e0bd, verified: 0xb5e4bd, alert: 0xe2ac70, idle: 0xa4afa4,
  };
  const baseEdge = new THREE.Color(0xc3c4b9);
  const pulseColor = new THREE.Color();
  const gateLights = gates.map(({ gate, outline }) => {
    const light = track(new THREE.SpriteMaterial({ map: glowMap, transparent: true,
      blending: THREE.AdditiveBlending, opacity: 0, depthWrite: false }));
    const sprite = new THREE.Sprite(light);
    sprite.scale.set(1.35, 1.50, 1);
    gate.add(sprite);
    return { x: gate.position.x, outline, light };
  });
  const packets = routes.map(() => {
    const packet = group();
    const core = track(new THREE.MeshBasicMaterial({ color: 0xbbe8c4, transparent: true }));
    const dot = new THREE.Mesh(track(new THREE.SphereGeometry(0.029, 12, 8)), core);
    packet.add(dot);
    const haloMaterial = track(new THREE.SpriteMaterial({
      map: glowMap, color: 0xa9e0bd, transparent: true, opacity: 0.55,
      blending: THREE.AdditiveBlending, depthWrite: false,
    }));
    const halo = new THREE.Sprite(haloMaterial);
    halo.scale.set(0.65, 0.65, 1);
    packet.add(halo);
    return { packet, core, haloMaterial };
  });
  const paths = routes.map((route) => {
    const points = route.map(vector);
    const lengths = [0];
    for (let i = 1; i < points.length; i++) lengths.push(lengths[i - 1] + points[i].distanceTo(points[i - 1]));
    return { points, lengths, total: lengths[lengths.length - 1] };
  });
  const place = (object, path, progress) => {
    const distance = Math.max(0, Math.min(1, progress)) * path.total;
    let i = 1;
    while (i < path.lengths.length - 1 && path.lengths[i] < distance) i++;
    const span = path.lengths[i] - path.lengths[i - 1];
    const fraction = span ? (distance - path.lengths[i - 1]) / span : 0;
    object.position.copy(path.points[i - 1]).lerp(path.points[i], fraction);
  };

  const phase = { value: 0 };
  const draw = () => renderer.render(scene, camera);
  const update = () => {
    const tone = host.dataset.artStatus in tones ? host.dataset.artStatus : "active";
    const color = tones[tone];
    pulseColor.setHex(color);
    const raw = host.dataset.artProgress;
    const progress = raw !== undefined && raw.trim() !== "" && Number.isFinite(Number(raw))
      ? Math.max(0, Math.min(1, Number(raw) / 100)) : null;
    evidence.color.setHex(tone === "alert" ? color : progress === 1 ? tones.verified : tones.idle);
    evidence.opacity = progress === null ? 0.70 : 0.42 + progress * 0.50;
    packets.forEach(({ packet, core, haloMaterial }, i) => {
      const p = (phase.value * 2 + i * 0.12) % 1;
      place(packet, paths[i], p);
      const opacity = Math.min(1, p * 14, (1 - p) * 14) * (tone === "idle" ? 0.52 : 1);
      core.color.setHex(color);
      core.opacity = opacity;
      haloMaterial.color.setHex(color);
      haloMaterial.opacity = opacity * 0.55;
    });
    for (const { x, outline, light } of gateLights) {
      const distance = Math.min(...packets.map(({ packet }) => Math.abs(x - packet.position.x)));
      const pulse = Math.max(0, 1 - distance / 0.60);
      outline.color.copy(baseEdge).lerp(pulseColor, pulse * 0.85);
      outline.opacity = 0.68 + pulse * 0.24;
      light.color.copy(pulseColor);
      light.opacity = pulse * pulse * (tone === "idle" ? 0.14 : 0.31);
    }
    draw();
  };
  const resize = () => {
    const { clientWidth: width, clientHeight: height } = host;
    if (!width || !height) return;
    const aspect = width / height;
    const vertical = Math.max(1.20, 3.03 / aspect);
    camera.left = -vertical * aspect;
    camera.right = vertical * aspect;
    camera.top = vertical;
    camera.bottom = -vertical;
    camera.updateProjectionMatrix();
    renderer.setSize(width, height, false);
    update();
  };
  let inView = true;
  let stopped = false;
  let userPaused = false;
  const motionControl = host.querySelector("[data-hero-motion]");
  const animation = gsap.to(phase, { value: 1, duration: 8, repeat: -1, ease: "none", onUpdate: update, paused: true });
  const sync = () => {
    if (stopped) return;
    canvas.style.visibility = preference.matches ? "hidden" : "visible";
    host.classList.toggle("is-rendered", !preference.matches);
    if (motionControl) {
      motionControl.hidden = preference.matches;
      motionControl.textContent = userPaused ? "Play" : "Pause";
      motionControl.setAttribute("aria-label", userPaused ? "Play illustration" : "Pause illustration");
    }
    if (preference.matches || userPaused || !inView || document.hidden) animation.pause();
    else animation.resume();
    resize();
  };
  const toggle = () => { userPaused = !userPaused; sync(); };
  const resizeObserver = new ResizeObserver(resize);
  const intersection = typeof IntersectionObserver === "undefined" ? null : new IntersectionObserver((entries) => {
    inView = entries[0].isIntersecting;
    sync();
  });
  const attributes = new MutationObserver(sync);
  const stop = () => {
    if (stopped) return;
    stopped = true;
    animation.kill();
    resizeObserver.disconnect();
    intersection?.disconnect();
    attributes.disconnect();
    document.removeEventListener("visibilitychange", sync);
    preference.removeEventListener("change", sync);
    motionControl?.removeEventListener("click", toggle);
    if (motionControl) motionControl.hidden = true;
    canvas.removeEventListener("webglcontextlost", stop);
    resources.forEach((resource) => resource.dispose());
    renderer.dispose();
    renderer.forceContextLoss();
    canvas.remove();
    host.classList.remove("is-rendered");
  };
  host.append(canvas);
  resizeObserver.observe(host);
  intersection?.observe(host);
  attributes.observe(host, { attributes: true, attributeFilter: ["data-art-status", "data-art-progress"] });
  document.addEventListener("visibilitychange", sync);
  preference.addEventListener("change", sync);
  motionControl?.addEventListener("click", toggle);
  canvas.addEventListener("webglcontextlost", stop, { once: true });
  sync();
  return stop;
}

