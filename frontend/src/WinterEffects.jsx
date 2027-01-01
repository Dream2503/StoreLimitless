import {useEffect, useRef} from "react";

/**
 * App-wide snowfall and lightweight per-folder snow-surface simulation.
 *
 * One canvas paints falling flakes behind the UI. A second transparent canvas
 * paints only the accumulated snow sitting on folder tops, using live DOM
 * bounds so the snow remains attached while scrolling and navigating.
 */
export default function WinterEffects() {
    const snowfallCanvasRef = useRef(null);
    const surfaceCanvasRef = useRef(null);

    useEffect(() => {
        const snowfallCanvas = snowfallCanvasRef.current;
        const surfaceCanvas = surfaceCanvasRef.current;
        const snowfallContext = snowfallCanvas?.getContext("2d", {alpha: true, desynchronized: true});
        const surfaceContext = surfaceCanvas?.getContext("2d", {alpha: true, desynchronized: true});
        if (!snowfallCanvas || !surfaceCanvas || !snowfallContext || !surfaceContext) return undefined;

        const motionPreference = window.matchMedia("(prefers-reduced-motion: reduce)");
        const surfaces = new Map();
        const pointer = {x: -1000, y: -1000, activeAt: 0};
        let width = 0;
        let height = 0;
        let pixelRatio = 1;
        let particles = [];
        let frameId = 0;
        let lastFrameAt = 0;
        let lastSurfaceSyncAt = 0;
        let running = false;
        let surfacesDirty = true;
        let particleColor = "rgba(255, 255, 255, 0.86)";
        let resizeObserver = null;
        let mutationObserver = null;

        const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

        const readParticleColor = () => {
            particleColor = window.getComputedStyle(document.documentElement)
                .getPropertyValue("--sl-winter-particle").trim() || "rgba(255, 255, 255, 0.86)";
        };

        const createParticle = (initialY = Math.random() * height) => {
            const depth = Math.random();
            return {
                x: Math.random() * width,
                y: initialY,
                radius: 0.65 + depth * 1.45,
                speed: 0.72 + depth * 1.15,
                vx: (Math.random() - 0.5) * 0.18,
                vy: 0,
                wind: (Math.random() - 0.5) * 0.035,
                drift: 0.16 + Math.random() * 0.72,
                frequency: 0.00045 + Math.random() * 0.0007,
                phase: Math.random() * Math.PI * 2,
                opacity: 0.2 + depth * 0.42,
            };
        };

        const particleCount = () => {
            const compact = window.innerWidth <= 700;
            const cores = Number(navigator.hardwareConcurrency) || 8;
            const memory = Number(navigator.deviceMemory) || 8;
            const lowPower = cores <= 4 || memory <= 4;
            if (compact) return lowPower ? 16 : 24;
            return lowPower ? 34 : 60;
        };

        const resizeCanvas = (canvas, context) => {
            canvas.width = Math.round(width * pixelRatio);
            canvas.height = Math.round(height * pixelRatio);
            canvas.style.width = width + "px";
            canvas.style.height = height + "px";
            context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
        };

        const resizeSurfaceProfile = (surface, nextWidth) => {
            const nextBins = clamp(Math.ceil(nextWidth / 4), 32, 192);
            if (surface.heights.length === nextBins) {
                surface.width = nextWidth;
                return;
            }

            const previous = surface.heights;
            const next = new Float32Array(nextBins);
            for (let index = 0; index < nextBins; index += 1) {
                const position = nextBins <= 1 ? 0 : (index / (nextBins - 1)) * (previous.length - 1);
                const left = Math.floor(position);
                const right = Math.min(previous.length - 1, left + 1);
                const mix = position - left;
                next[index] = previous[left] * (1 - mix) + previous[right] * mix;
            }
            surface.heights = next;
            surface.scratch = new Float32Array(nextBins);
            surface.width = nextWidth;
        };

        const createSurface = (element, measuredWidth) => {
            const bins = clamp(Math.ceil(measuredWidth / 4), 32, 192);
            const heights = new Float32Array(bins);
            // A trace of settled powder prevents a perfectly empty, ruler-flat edge.
            for (let index = 0; index < bins; index += 1) {
                heights[index] = 0.18 + Math.random() * 0.45;
            }
            const surface = {element, width: measuredWidth, heights, scratch: new Float32Array(bins), rect: null};
            resizeObserver?.observe(element);
            return surface;
        };

        const syncFolderSurfaces = () => {
            const elements = document.querySelectorAll(".sl-winter-folder");
            const present = new Set();

            for (const element of elements) {
                present.add(element);
                if (!surfaces.has(element)) {
                    const rect = element.getBoundingClientRect();
                    surfaces.set(element, createSurface(element, Math.max(1, rect.width)));
                }
            }

            for (const [element, surface] of surfaces) {
                if (!present.has(element) || !element.isConnected) {
                    resizeObserver?.unobserve(element);
                    surfaces.delete(element);
                } else {
                    const rect = element.getBoundingClientRect();
                    resizeSurfaceProfile(surface, Math.max(1, rect.width));
                    surface.rect = rect;
                }
            }
            surfacesDirty = false;
            lastSurfaceSyncAt = performance.now();
        };

        const updateSurfaceBounds = () => {
            for (const surface of surfaces.values()) {
                if (!surface.element.isConnected) {
                    surfacesDirty = true;
                    continue;
                }
                const rect = surface.element.getBoundingClientRect();
                if (Math.abs(rect.width - surface.width) > 1) {
                    resizeSurfaceProfile(surface, Math.max(1, rect.width));
                }
                surface.rect = rect;
            }
        };

        const depositSnow = (surface, position, amount) => {
            const heights = surface.heights;
            const centre = clamp(Math.round(position), 0, heights.length - 1);
            const spread = [
                [-3, 0.12], [-2, 0.27], [-1, 0.56],
                [0, 1], [1, 0.56], [2, 0.27], [3, 0.12],
            ];

            for (const [offset, weight] of spread) {
                const index = centre + offset;
                if (index < 0 || index >= heights.length) continue;
                heights[index] = Math.min(10.5, heights[index] + amount * weight);
            }
        };

        const settleSnow = (surface) => {
            const current = surface.heights;
            const next = surface.scratch;
            for (let index = 0; index < current.length; index += 1) {
                const left = current[Math.max(0, index - 1)];
                const right = current[Math.min(current.length - 1, index + 1)];
                // A little granular creep moves sharp deposits into nearby low spots.
                next[index] = clamp(current[index] + ((left + right) * 0.5 - current[index]) * 0.018, 0, 10.5);
            }
            surface.heights = next;
            surface.scratch = current;
        };

        const collideWithFolders = (particle, previousY) => {
            for (const surface of surfaces.values()) {
                const rect = surface.rect;
                if (!rect || rect.width < 90 || rect.height <= 0) continue;
                if (rect.bottom < -12 || rect.top > height + 8) continue;

                // Leave the far-right action-button area completely clear.
                const left = rect.left + 3;
                const right = rect.right - Math.min(72, rect.width * 0.24);
                if (particle.x < left || particle.x > right) continue;

                const ratio = (particle.x - left) / Math.max(1, right - left);
                const index = clamp(Math.floor(ratio * (surface.heights.length - 1)), 0, surface.heights.length - 1);
                const surfaceY = rect.top - surface.heights[index];

                if (previousY + particle.radius <= surfaceY + 1
                    && particle.y + particle.radius >= surfaceY - 0.5
                    && particle.y < rect.top + 3) {
                    depositSnow(surface, ratio * (surface.heights.length - 1), 0.28 + particle.radius * 0.2);
                    return true;
                }
            }
            return false;
        };

        const drawSnowSurface = (surface) => {
            const rect = surface.rect;
            if (!rect || rect.width < 90 || rect.height <= 0) return;
            if (rect.bottom < -12 || rect.top > height + 8) return;

            const left = rect.left + 3;
            const right = rect.right - Math.min(72, rect.width * 0.24);
            const span = right - left;
            if (span < 30) return;

            const heights = surface.heights;
            const last = heights.length - 1;
            const yAt = index => rect.top - heights[index];
            const xAt = index => left + (index / last) * span;

            surfaceContext.beginPath();
            surfaceContext.moveTo(left, rect.top + 2.5);
            surfaceContext.lineTo(left, yAt(0));

            let previousX = left;
            let previousY = yAt(0);
            for (let index = 1; index <= last; index += 1) {
                const x = xAt(index);
                const y = yAt(index);
                surfaceContext.quadraticCurveTo(
                    previousX,
                    previousY,
                    (previousX + x) * 0.5,
                    (previousY + y) * 0.5,
                );
                previousX = x;
                previousY = y;
            }

            surfaceContext.lineTo(right, rect.top + 2.5);
            surfaceContext.closePath();

            const gradient = surfaceContext.createLinearGradient(0, rect.top - 12, 0, rect.top + 4);
            gradient.addColorStop(0, "rgba(255, 255, 255, 0.99)");
            gradient.addColorStop(0.46, "rgba(248, 251, 254, 0.98)");
            gradient.addColorStop(1, "rgba(226, 237, 246, 0.94)");

            surfaceContext.save();
            surfaceContext.shadowColor = "rgba(13, 24, 34, 0.22)";
            surfaceContext.shadowBlur = 4;
            surfaceContext.shadowOffsetY = 2;
            surfaceContext.fillStyle = gradient;
            surfaceContext.fill();
            surfaceContext.restore();
        };

        const resizeAll = () => {
            width = Math.max(1, window.innerWidth);
            height = Math.max(1, window.innerHeight);
            pixelRatio = Math.min(window.devicePixelRatio || 1, width <= 700 ? 1.25 : 1.5);
            resizeCanvas(snowfallCanvas, snowfallContext);
            resizeCanvas(surfaceCanvas, surfaceContext);
            particles = Array.from({length: particleCount()}, () => createParticle());
            surfacesDirty = true;
        };

        const render = timestamp => {
            if (!running) return;
            frameId = window.requestAnimationFrame(render);

            // Keep canvas work bounded to 30fps even on high-refresh displays.
            if (timestamp - lastFrameAt < 1000 / 30) return;
            const delta = lastFrameAt ? Math.min(2.5, (timestamp - lastFrameAt) / (1000 / 60)) : 1;
            lastFrameAt = timestamp;

            if (surfacesDirty || timestamp - lastSurfaceSyncAt > 900) syncFolderSurfaces();
            updateSurfaceBounds();

            snowfallContext.clearRect(0, 0, width, height);
            snowfallContext.fillStyle = particleColor;

            for (const particle of particles) {
                const previousY = particle.y;

                // LeetCode-style pointer interaction: nearby flakes are gently
                // stirred aside rather than staying on perfectly parallel tracks.
                if (timestamp - pointer.activeAt < 1200) {
                    const dx = particle.x - pointer.x;
                    const dy = particle.y - pointer.y;
                    const distanceSquared = dx * dx + dy * dy;
                    const influenceRadius = 112;
                    if (distanceSquared > 1 && distanceSquared < influenceRadius * influenceRadius) {
                        const distance = Math.sqrt(distanceSquared);
                        const force = (1 - distance / influenceRadius) * 0.24;
                        particle.vx += (dx / distance) * force;
                        particle.vy += (dy / distance) * force * 0.3;
                    }
                }

                particle.vx = clamp(particle.vx * 0.965 + particle.wind, -1.15, 1.15);
                particle.vy = clamp(particle.vy * 0.94, -0.65, 0.65);
                particle.x += particle.vx * delta
                    + Math.sin(timestamp * particle.frequency + particle.phase) * particle.drift * 0.045 * delta;
                particle.y += (particle.speed + particle.vy) * delta;

                if (collideWithFolders(particle, previousY)) {
                    Object.assign(particle, createParticle(-particle.radius));
                    continue;
                }

                if (particle.y - particle.radius > height) {
                    Object.assign(particle, createParticle(-particle.radius));
                }
                if (particle.x < -5) particle.x = width + 4;
                else if (particle.x > width + 5) particle.x = -4;

                snowfallContext.globalAlpha = particle.opacity;
                snowfallContext.beginPath();
                snowfallContext.arc(particle.x, particle.y, particle.radius, 0, Math.PI * 2);
                snowfallContext.fill();
            }
            snowfallContext.globalAlpha = 1;

            surfaceContext.clearRect(0, 0, width, height);
            for (const surface of surfaces.values()) {
                settleSnow(surface);
                drawSnowSurface(surface);
            }
        };

        const stop = () => {
            running = false;
            if (frameId) window.cancelAnimationFrame(frameId);
            frameId = 0;
            lastFrameAt = 0;
            snowfallContext.clearRect(0, 0, width, height);
            surfaceContext.clearRect(0, 0, width, height);
        };

        const start = () => {
            if (running || motionPreference.matches || document.visibilityState === "hidden") return;
            snowfallCanvas.hidden = false;
            surfaceCanvas.hidden = false;
            running = true;
            lastFrameAt = 0;
            surfacesDirty = true;
            frameId = window.requestAnimationFrame(render);
        };

        const handleVisibilityChange = () => {
            if (document.visibilityState === "hidden") stop();
            else start();
        };

        const handleMotionPreferenceChange = () => {
            if (motionPreference.matches) {
                stop();
                snowfallCanvas.hidden = true;
                surfaceCanvas.hidden = true;
            } else {
                start();
            }
        };

        const handlePointerMove = event => {
            pointer.x = event.clientX;
            pointer.y = event.clientY;
            pointer.activeAt = performance.now();
        };

        readParticleColor();
        resizeAll();
        snowfallCanvas.hidden = motionPreference.matches;
        surfaceCanvas.hidden = motionPreference.matches;

        if (typeof ResizeObserver !== "undefined") {
            resizeObserver = new ResizeObserver(() => {
                surfacesDirty = true;
            });
        }
        if (typeof MutationObserver !== "undefined" && document.body) {
            mutationObserver = new MutationObserver(() => {
                surfacesDirty = true;
            });
            mutationObserver.observe(document.body, {childList: true, subtree: true});
        }

        window.addEventListener("resize", resizeAll, {passive: true});
        window.addEventListener("pointermove", handlePointerMove, {passive: true});
        document.addEventListener("visibilitychange", handleVisibilityChange);
        if (typeof motionPreference.addEventListener === "function") {
            motionPreference.addEventListener("change", handleMotionPreferenceChange);
        } else {
            motionPreference.addListener(handleMotionPreferenceChange);
        }

        const themeObserver = typeof MutationObserver === "undefined" ? null : new MutationObserver(readParticleColor);
        themeObserver?.observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});

        syncFolderSurfaces();
        start();

        return () => {
            stop();
            resizeObserver?.disconnect();
            mutationObserver?.disconnect();
            themeObserver?.disconnect();
            window.removeEventListener("resize", resizeAll);
            window.removeEventListener("pointermove", handlePointerMove);
            document.removeEventListener("visibilitychange", handleVisibilityChange);
            if (typeof motionPreference.removeEventListener === "function") {
                motionPreference.removeEventListener("change", handleMotionPreferenceChange);
            } else {
                motionPreference.removeListener(handleMotionPreferenceChange);
            }
        };
    }, []);

    return <>
        <canvas ref={snowfallCanvasRef} className="sl-winter-snowfall" aria-hidden="true"/>
        <canvas ref={surfaceCanvasRef} className="sl-winter-surfaces" aria-hidden="true"/>
    </>;
}
