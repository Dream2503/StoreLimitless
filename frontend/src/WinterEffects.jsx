import {useEffect, useRef} from "react";

/**
 * App-wide snowfall and a small granular snow simulation.
 *
 * Flakes have independent velocity and gravity. Folder tops are dynamic
 * collision surfaces with a height profile. When a folder is picked up, its
 * snow loses support and becomes free-moving grains which can settle on lower
 * folders or the viewport floor.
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
        const snowGrains = [];
        const pointer = {
            x: -1000, y: -1000, vx: 0, vy: 0, lastAt: 0, activeAt: 0,
            brushSegments: [],
        };

        let width = 0;
        let height = 0;
        let pixelRatio = 1;
        let flakes = [];
        let frameId = 0;
        let lastFrameAt = 0;
        let lastSurfaceSyncAt = 0;
        let running = false;
        let surfacesDirty = true;
        let particleColor = "rgba(255, 255, 255, 0.86)";
        let resizeObserver = null;
        let mutationObserver = null;
        let maxGrains = 280;

        const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
        const randomBetween = (min, max) => min + Math.random() * (max - min);

        const readParticleColor = () => {
            particleColor = window.getComputedStyle(document.documentElement)
                .getPropertyValue("--sl-winter-particle").trim() || "rgba(255, 255, 255, 0.86)";
        };

        const createFlake = (initialY = Math.random() * height) => {
            const depth = Math.random();
            return {
                x: Math.random() * width,
                y: initialY,
                radius: 0.55 + depth * 1.55,
                speed: 0.82 + depth * 1.38,
                vx: randomBetween(-0.12, 0.12),
                vy: 0,
                wind: randomBetween(-0.018, 0.018),
                drift: 0.18 + Math.random() * 0.78,
                frequency: 0.00045 + Math.random() * 0.0007,
                phase: Math.random() * Math.PI * 2,
                opacity: 0.18 + depth * 0.46,
            };
        };

        const getFlakeCount = () => {
            const compact = window.innerWidth <= 700;
            const cores = Number(navigator.hardwareConcurrency) || 8;
            const memory = Number(navigator.deviceMemory) || 8;
            const lowPower = cores <= 4 || memory <= 4;
            if (compact) return lowPower ? 28 : 48;
            return lowPower ? 112 : 210;
        };

        const resizeCanvas = (canvas, context) => {
            canvas.width = Math.round(width * pixelRatio);
            canvas.height = Math.round(height * pixelRatio);
            canvas.style.width = width + "px";
            canvas.style.height = height + "px";
            context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
        };

        const resizeProfile = (surface, nextWidth) => {
            const nextCount = clamp(Math.ceil(nextWidth / 4), 32, 192);
            if (surface.heights.length === nextCount) {
                surface.width = nextWidth;
                return;
            }

            const previous = surface.heights;
            const next = new Float32Array(nextCount);
            for (let index = 0; index < nextCount; index += 1) {
                const position = nextCount <= 1 ? 0 : (index / (nextCount - 1)) * (previous.length - 1);
                const left = Math.floor(position);
                const right = Math.min(previous.length - 1, left + 1);
                const mix = position - left;
                next[index] = previous[left] * (1 - mix) + previous[right] * mix;
            }

            surface.heights = next;
            surface.scratch = new Float32Array(nextCount);
            surface.width = nextWidth;
        };

        const createSurface = (element, key, measuredWidth) => {
            const count = clamp(Math.ceil(measuredWidth / 4), 32, 192);
            const heights = new Float32Array(count);

            const surface = {
                key, element, width: measuredWidth, heights,
                scratch: new Float32Array(count),
                rect: null, released: false, lastSeenAt: performance.now(),
            };
            resizeObserver?.observe(element);
            return surface;
        };

        const syncFolderSurfaces = () => {
            const elements = document.querySelectorAll("[data-winter-surface-key], [data-winter-shelf]");
            const present = new Set();

            for (const element of elements) {
                const key = element.getAttribute("data-winter-surface-key") || ("shelf:" + element.getAttribute("data-winter-shelf"));
                if (!key) continue;
                present.add(key);

                let surface = surfaces.get(key);
                if (!surface) {
                    const rect = element.getBoundingClientRect();
                    surface = createSurface(element, key, Math.max(1, rect.width));
                    surface.kind = element.hasAttribute("data-winter-shelf") ? "shelf" : "folder";
                    surfaces.set(key, surface);
                } else if (surface.element !== element) {
                    const previousElement = surface.element;
                    const previousOpacity = previousElement?.style.opacity;
                    const previousWasDragged = previousOpacity !== "" && Number(previousOpacity) <= 0.05
                        && previousElement.style.pointerEvents === "none";
                    if (previousWasDragged && !surface.released) {
                        spillSurfaceSnow(surface, surface.rect || previousElement.getBoundingClientRect());
                    }
                    if (previousElement) resizeObserver?.unobserve(previousElement);
                    surface.element = element;
                    surface.kind = element.hasAttribute("data-winter-shelf") ? "shelf" : "folder";
                    resizeObserver?.observe(element);
                }
                surface.lastSeenAt = performance.now();
            }

            for (const [key, surface] of surfaces) {
                if (!present.has(key) && surface.element && !surface.element.isConnected) {
                    resizeObserver?.unobserve(surface.element);
                    surface.element = null;
                    surface.rect = null;
                }
            }

            // Retain recent off-route folder profiles without growing forever.
            if (surfaces.size > 360) {
                const stale = [...surfaces.values()]
                    .filter(surface => !surface.element)
                    .sort((a, b) => a.lastSeenAt - b.lastSeenAt);
                while (surfaces.size > 300 && stale.length) surfaces.delete(stale.shift().key);
            }

            surfacesDirty = false;
            lastSurfaceSyncAt = performance.now();
        };

        const addGrain = grain => {
            if (snowGrains.length >= maxGrains) snowGrains.shift();
            snowGrains.push(grain);
        };

        const makeSnowGrain = (x, y, mass, velocityX = 0, velocityY = 0) => ({
            x, y, previousY: y,
            vx: velocityX + randomBetween(-0.42, 0.42),
            vy: velocityY + randomBetween(0.05, 0.35),
            radius: 0.68 + Math.min(1.15, mass * 0.15) + Math.random() * 0.22,
            mass: clamp(mass, 0.08, 1.65),
            opacity: randomBetween(0.68, 0.96),
            wobble: Math.random() * Math.PI * 2,
        });

        const depositProfile = (heights, position, amount, maximum = 30) => {
            const centre = clamp(Math.round(position), 0, heights.length - 1);
            const spread = [
                [-5, 0.06], [-4, 0.13], [-3, 0.26], [-2, 0.48], [-1, 0.76],
                [0, 1], [1, 0.76], [2, 0.48], [3, 0.26], [4, 0.13], [5, 0.06],
            ];
            for (const [offset, weight] of spread) {
                const index = centre + offset;
                if (index < 0 || index >= heights.length) continue;
                heights[index] = Math.min(maximum, heights[index] + amount * weight);
            }
        };

        const spillSurfaceSnow = (surface, rect) => {
            if (!rect || surface.released) return;
            const heights = surface.heights;
            const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
            const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
            const span = Math.max(1, right - left);
            const stride = Math.max(1, Math.floor(heights.length / 66));
            const horizontalKick = clamp(pointer.vx * 0.09, -2.4, 2.4);
            const verticalKick = clamp(Math.max(0, pointer.vy) * 0.035, 0, 1.8);

            for (let index = 0; index < heights.length; index += stride) {
                const mass = heights[index];
                if (mass < 0.16) continue;
                const x = left + (index / Math.max(1, heights.length - 1)) * span;
                const y = rect.top - mass * 0.75 - 0.5;
                addGrain(makeSnowGrain(x, y, Math.min(1.65, mass * 0.22 + 0.24), horizontalKick, verticalKick));
                heights[index] = Math.max(0, mass * 0.04);
            }
            surface.released = true;
        };

        const shedSurfaceSnow = (surface, rect, deltaX, deltaY) => {
            const speed = Math.hypot(deltaX, deltaY);
            if (speed < 2.2) return;

            const fraction = clamp((speed - 1.5) * 0.025, 0.035, 0.22);
            const heights = surface.heights;
            const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
            const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
            const span = Math.max(1, right - left);
            const stride = Math.max(1, Math.floor(heights.length / 18));
            const kickX = clamp(deltaX * 0.12, -2.8, 2.8);
            const kickY = clamp(Math.max(0.2, deltaY * 0.04), 0.2, 2.2);

            for (let index = 0; index < heights.length; index += stride) {
                const mass = heights[index] * fraction;
                if (mass < 0.055) continue;
                const x = left + (index / Math.max(1, heights.length - 1)) * span;
                const y = rect.top - heights[index] * 0.75;
                addGrain(makeSnowGrain(x, y, Math.min(1.4, mass), kickX, kickY));
                heights[index] = Math.max(0, heights[index] - mass);
            }
        };

        const updateSurfaceBounds = () => {
            for (const surface of surfaces.values()) {
                const element = surface.element;
                if (!element?.isConnected) {
                    surface.rect = null;
                    continue;
                }

                // Dashboard drag intentionally hides the source card with
                // opacity:0 and pointer-events:none while its preview moves.
                const opacity = element.style.opacity;
                const isBeingDragged = opacity !== "" && Number(opacity) <= 0.05
                    && element.style.pointerEvents === "none";

                if (isBeingDragged) {
                    if (!surface.released) spillSurfaceSnow(surface, surface.rect || element.getBoundingClientRect());
                    surface.rect = null;
                    continue;
                }

                if (surface.released) {
                    // A cancelled/re-shown folder starts clean; its old snow
                    // is already falling independently through the scene.
                    surface.heights.fill(0);
                    surface.released = false;
                }

                const rect = element.getBoundingClientRect();
                if (Math.abs(rect.width - surface.width) > 1) resizeProfile(surface, Math.max(1, rect.width));

                if (surface.rect) {
                    const deltaX = rect.left - surface.rect.left;
                    const deltaY = rect.top - surface.rect.top;
                    if (element.hasAttribute("data-winter-moving")
                        && (Math.abs(deltaX) > 0.5 || Math.abs(deltaY) > 0.5)) {
                        shedSurfaceSnow(surface, surface.rect, deltaX, deltaY);
                    }
                }
                surface.rect = rect;
            }
        };

        const relaxProfile = (surface, delta) => {
            const current = surface.heights;
            const next = surface.scratch;
            next.set(current);

            // Snow only slumps when a local slope becomes too steep. Moving
            // material downhill conserves the pile instead of fading it into
            // an artificial flat line.
            const criticalSlope = 1.05;
            const flow = Math.min(0.22, 0.085 * delta);
            for (let pass = 0; pass < 2; pass += 1) {
                for (let index = 0; index < next.length - 1; index += 1) {
                    const difference = next[index] - next[index + 1];
                    const excess = Math.abs(difference) - criticalSlope;
                    if (excess <= 0) continue;
                    const moved = Math.min(excess * flow, Math.abs(difference) * 0.24);
                    if (difference > 0) {
                        next[index] -= moved;
                        next[index + 1] += moved;
                    } else {
                        next[index] += moved;
                        next[index + 1] -= moved;
                    }
                }
            }

            surface.heights = next;
            surface.scratch = current;
        };

        const collideFlakeWithFolders = (flake, previousY) => {
            for (const surface of surfaces.values()) {
                const rect = surface.rect;
                if (surface.kind === "shelf" || surface.released || !rect || rect.width < 90 || rect.height <= 0) continue;
                if (rect.bottom < -12 || rect.top > height + 8) continue;

                const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
                const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
                if (flake.x < left || flake.x > right) continue;

                const ratio = (flake.x - left) / Math.max(1, right - left);
                const index = clamp(Math.round(ratio * (surface.heights.length - 1)), 0, surface.heights.length - 1);
                const top = rect.top - surface.heights[index];

                if (previousY + flake.radius <= top + 1
                    && flake.y + flake.radius >= top
                    && flake.y < rect.top + 4) {
                    depositProfile(surface.heights, index, surface.kind === "shelf" ? 0.16 + flake.radius * 0.035 : 0.18 + flake.radius * 0.045, surface.kind === "shelf" ? 12 : 30);
                    return true;
                }
            }
            return false;
        };

        const collideFlakeWithShelf = (flake, previousY) => {
            for (const surface of surfaces.values()) {
                if (surface.kind !== "shelf" || surface.released || !surface.rect) continue;
                const rect = surface.rect;
                if (flake.x < rect.left || flake.x > rect.right) continue;
                const ratio = (flake.x - rect.left) / Math.max(1, rect.width);
                const index = clamp(Math.round(ratio * (surface.heights.length - 1)), 0, surface.heights.length - 1);
                const top = rect.top - surface.heights[index];
                if (previousY + flake.radius <= top + 1
                    && flake.y + flake.radius >= top
                    && flake.vy + flake.speed > 0) {
                    depositProfile(surface.heights, index, 0.16 + flake.radius * 0.035, 12);
                    return true;
                }
            }
            return false;
        };

        const collideGrainWithShelf = grain => {
            for (const surface of surfaces.values()) {
                if (surface.kind !== "shelf" || surface.released || !surface.rect) continue;
                const rect = surface.rect;
                if (grain.x < rect.left || grain.x > rect.right) continue;
                const ratio = (grain.x - rect.left) / Math.max(1, rect.width);
                const index = clamp(Math.round(ratio * (surface.heights.length - 1)), 0, surface.heights.length - 1);
                const top = rect.top - surface.heights[index];
                if (grain.previousY + grain.radius <= top + 1
                    && grain.y + grain.radius >= top
                    && grain.vy >= 0) {
                    depositProfile(surface.heights, index, grain.mass * 0.82, 12);
                    return true;
                }
            }
            return false;
        };

        const collideGrainWithFolders = grain => {
            for (const surface of surfaces.values()) {
                const rect = surface.rect;
                if (surface.kind === "shelf" || surface.released || !rect || rect.width < 90 || rect.height <= 0) continue;
                if (rect.bottom < -12 || rect.top > height + 8) continue;

                const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
                const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
                if (grain.x < left || grain.x > right) continue;

                const ratio = (grain.x - left) / Math.max(1, right - left);
                const index = clamp(Math.round(ratio * (surface.heights.length - 1)), 0, surface.heights.length - 1);
                const top = rect.top - surface.heights[index];

                if (grain.previousY + grain.radius <= top + 1
                    && grain.y + grain.radius >= top
                    && grain.vy >= 0) {
                    depositProfile(surface.heights, index, grain.mass * 0.82, surface.kind === "shelf" ? 12 : 30);
                    return true;
                }
            }
            return false;
        };

        const brushSnowSurfaces = () => {
            if (!pointer.brushSegments.length) return;

            // A soft round brush clears only the snow mound under the cursor.
            const brushRadius = window.innerWidth <= 700 ? 21 : 27;
            const segments = pointer.brushSegments.splice(0, 24);
            let emittedGrains = 0;
            const grainBudget = window.innerWidth <= 700 ? 10 : 22;

            for (const surface of surfaces.values()) {
                if (surface.released || !surface.rect || !surface.element) continue;
                const rect = surface.rect;
                if (rect.bottom < -brushRadius || rect.top > height + brushRadius) continue;

                const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
                const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
                const span = Math.max(1, right - left);
                const heights = surface.heights;
                const last = heights.length - 1;

                for (const segment of segments) {
                    if (emittedGrains >= grainBudget) break;
                    const dx = segment.x2 - segment.x1;
                    const dy = segment.y2 - segment.y1;
                    const lengthSquared = dx * dx + dy * dy;
                    if (lengthSquared < 2.5) continue;
                    const length = Math.sqrt(lengthSquared);
                    const directionX = dx / length;
                    const directionY = dy / length;
                    const speed = clamp(length / 9, 0.55, 2.2);

                    const minX = Math.max(left, Math.min(segment.x1, segment.x2) - brushRadius);
                    const maxX = Math.min(right, Math.max(segment.x1, segment.x2) + brushRadius);
                    if (maxX <= minX) continue;

                    const firstIndex = clamp(Math.floor(((minX - left) / span) * last), 0, last);
                    const finalIndex = clamp(Math.ceil(((maxX - left) / span) * last), 0, last);

                    for (let index = firstIndex; index <= finalIndex; index += 1) {
                        const snowHeight = heights[index];
                        if (snowHeight < 0.18) continue;

                        const x = left + (index / last) * span;
                        const y = rect.top - snowHeight;
                        const t = lengthSquared > 0
                            ? clamp(((x - segment.x1) * dx + (y - segment.y1) * dy) / lengthSquared, 0, 1)
                            : 0;
                        const nearestX = segment.x1 + dx * t;
                        const nearestY = segment.y1 + dy * t;
                        const distance = Math.hypot(x - nearestX, y - nearestY);
                        if (distance >= brushRadius) continue;

                        const influence = 1 - distance / brushRadius;
                        // A pass removes only a little powder, so the user can
                        // brush repeatedly and reveal the card gradually.
                        const removed = Math.min(
                            snowHeight,
                            (0.12 + influence * 0.56) * speed,
                        );
                        if (removed < 0.12) continue;
                        heights[index] = Math.max(0, snowHeight - removed);

                        // A few nearby profile cells are combined into each
                        // grain. This looks like powder scattering without
                        // spawning an excessive number of particles.
                        if ((index % 3 === 0 || removed > 0.72) && emittedGrains < grainBudget) {
                            const kick = 0.9 + influence * 2.0;
                            const grain = makeSnowGrain(
                                x,
                                y,
                                clamp(removed * 1.25, 0.12, 1.65),
                                directionX * kick + randomBetween(-0.45, 0.45),
                                -0.45 - influence * 1.2 + randomBetween(-0.35, 0.3) + directionY * 0.35,
                            );
                            addGrain(grain);
                            emittedGrains += 1;
                        }
                    }
                }
            }
        };

        const drawSnowProfile = (context, heights, left, right, baseline, maximumHeight, alpha = 1) => {
            if (!heights.length || right <= left) return;
            let accumulatedHeight = 0;
            for (const value of heights) accumulatedHeight = Math.max(accumulatedHeight, value);
            // No snow means no painted baseline, shadow or placeholder stripe.
            if (accumulatedHeight < 0.28) return;
            const last = heights.length - 1;
            const xAt = index => left + (index / last) * (right - left);
            const yAt = index => baseline - heights[index];

            context.beginPath();
            context.moveTo(left, baseline);
            context.lineTo(left, yAt(0));
            let previousX = left;
            let previousY = yAt(0);

            for (let index = 1; index <= last; index += 1) {
                const x = xAt(index);
                const y = yAt(index);
                context.quadraticCurveTo(previousX, previousY, (previousX + x) * 0.5, (previousY + y) * 0.5);
                previousX = x;
                previousY = y;
            }

            context.quadraticCurveTo(previousX, previousY, right, previousY);
            context.lineTo(right, baseline);
            context.closePath();
            const gradient = context.createLinearGradient(0, baseline - maximumHeight, 0, baseline + 3);
            gradient.addColorStop(0, "rgba(255, 255, 255, 0.98)");
            gradient.addColorStop(0.52, "rgba(248, 251, 254, 0.97)");
            gradient.addColorStop(1, "rgba(225, 237, 246, 0.94)");

            context.save();
            context.globalAlpha = alpha;
            context.shadowColor = "rgba(13, 24, 34, 0.24)";
            context.shadowBlur = 4;
            context.shadowOffsetY = 2;
            context.fillStyle = gradient;
            context.fill();
            context.restore();
        };

        const drawSurface = surface => {
            const rect = surface.rect;
            if (surface.released || !rect || rect.width < 90 || rect.height <= 0) return;
            if (rect.bottom < -12 || rect.top > height + 8) return;
            const left = surface.kind === "shelf" ? rect.left : rect.left + 2;
            const right = surface.kind === "shelf" ? rect.right : rect.right - 2;
            drawSnowProfile(surfaceContext, surface.heights, left, right, rect.top, 30);
        };

        const drawSnowGrains = () => {
            for (const grain of snowGrains) {
                surfaceContext.globalAlpha = grain.opacity;
                surfaceContext.fillStyle = "#f8fbff";
                surfaceContext.beginPath();
                surfaceContext.arc(grain.x, grain.y, grain.radius, 0, Math.PI * 2);
                surfaceContext.fill();
            }
            surfaceContext.globalAlpha = 1;
        };

        const updateSnowGrains = delta => {
            for (let index = snowGrains.length - 1; index >= 0; index -= 1) {
                const grain = snowGrains[index];
                grain.previousY = grain.y;
                grain.vy = Math.min(4.6, grain.vy + 0.105 * delta);
                grain.vx *= Math.pow(0.985, delta);
                grain.vx += Math.sin(grain.y * 0.028 + grain.wobble) * 0.008 * delta;
                grain.x += grain.vx * delta;
                grain.y += grain.vy * delta;

                if (collideGrainWithFolders(grain) || collideGrainWithShelf(grain)) {
                    snowGrains.splice(index, 1);
                    continue;
                }

                if (grain.y - grain.radius > height + 8 || grain.x < -18 || grain.x > width + 18) {
                    snowGrains.splice(index, 1);
                }
            }
        };

        const updateFlakes = (timestamp, delta) => {
            snowfallContext.clearRect(0, 0, width, height);
            snowfallContext.fillStyle = particleColor;

            for (const flake of flakes) {
                const previousY = flake.y;

                if (timestamp - pointer.activeAt < 900) {
                    const dx = flake.x - pointer.x;
                    const dy = flake.y - pointer.y;
                    const distanceSquared = dx * dx + dy * dy;
                    const radius = 96;
                    if (distanceSquared > 1 && distanceSquared < radius * radius) {
                        const distance = Math.sqrt(distanceSquared);
                        const force = (1 - distance / radius) * 0.2;
                        flake.vx += (dx / distance) * force;
                        flake.vy += (dy / distance) * force * 0.18;
                    }
                }

                flake.vx = clamp(flake.vx * 0.975 + flake.wind, -0.9, 0.9);
                flake.vy = clamp(flake.vy * 0.94, -0.35, 0.5);
                flake.x += flake.vx * delta
                    + Math.sin(timestamp * flake.frequency + flake.phase) * flake.drift * 0.055 * delta;
                flake.y += (flake.speed + flake.vy) * delta;

                if (collideFlakeWithFolders(flake, previousY) || collideFlakeWithShelf(flake, previousY)) {
                    Object.assign(flake, createFlake(-flake.radius));
                    continue;
                }

                // Flakes below the marked shelf/viewport simply disappear.
                if (flake.y - flake.radius > height) Object.assign(flake, createFlake(-flake.radius));
                if (flake.x < -5) flake.x = width + 4;
                else if (flake.x > width + 5) flake.x = -4;

                snowfallContext.globalAlpha = flake.opacity;
                snowfallContext.beginPath();
                snowfallContext.arc(flake.x, flake.y, flake.radius, 0, Math.PI * 2);
                snowfallContext.fill();
            }
            snowfallContext.globalAlpha = 1;
        };

        const resizeAll = () => {
            width = Math.max(1, window.innerWidth);
            height = Math.max(1, window.innerHeight);
            pixelRatio = Math.min(window.devicePixelRatio || 1, width <= 700 ? 1.25 : 1.5);
            maxGrains = width <= 700 ? 120 : 280;

            resizeCanvas(snowfallCanvas, snowfallContext);
            resizeCanvas(surfaceCanvas, surfaceContext);
            flakes = Array.from({length: getFlakeCount()}, () => createFlake());

            surfacesDirty = true;
        };

        const render = timestamp => {
            if (!running) return;
            frameId = window.requestAnimationFrame(render);

            if (timestamp - lastFrameAt < 1000 / 30) return;
            const delta = lastFrameAt ? Math.min(2.2, (timestamp - lastFrameAt) / (1000 / 60)) : 1;
            lastFrameAt = timestamp;

            if (surfacesDirty || timestamp - lastSurfaceSyncAt > 650) syncFolderSurfaces();
            updateSurfaceBounds();
            updateFlakes(timestamp, delta);
            brushSnowSurfaces();
            updateSnowGrains(delta);

            surfaceContext.clearRect(0, 0, width, height);
            for (const surface of surfaces.values()) {
                if (!surface.element || surface.released || !surface.rect) continue;
                relaxProfile(surface, delta);
                drawSurface(surface);
            }
            drawSnowGrains();
        };

        const stop = () => {
            running = false;
            if (frameId) window.cancelAnimationFrame(frameId);
            frameId = 0;
            lastFrameAt = 0;
            pointer.brushSegments.length = 0;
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
            const now = performance.now();
            const previousX = pointer.x;
            const previousY = pointer.y;
            const elapsed = Math.max(8, now - (pointer.lastAt || now));
            pointer.vx = clamp(((event.clientX - pointer.x) / elapsed) * 16.67, -18, 18);
            pointer.vy = clamp(((event.clientY - pointer.y) / elapsed) * 16.67, -18, 18);

            if ((event.pointerType === "mouse" || event.pointerType === "pen")
                && previousX > -500
                && Math.hypot(event.clientX - previousX, event.clientY - previousY) > 1) {
                pointer.brushSegments.push({
                    x1: previousX,
                    y1: previousY,
                    x2: event.clientX,
                    y2: event.clientY,
                });
                // Bound queued input when a tab is briefly busy.
                if (pointer.brushSegments.length > 96) {
                    pointer.brushSegments.splice(0, pointer.brushSegments.length - 96);
                }
            }

            pointer.x = event.clientX;
            pointer.y = event.clientY;
            pointer.lastAt = now;
            pointer.activeAt = now;
        };

        readParticleColor();
        resizeAll();
        snowfallCanvas.hidden = motionPreference.matches;
        surfaceCanvas.hidden = motionPreference.matches;

        if (typeof ResizeObserver !== "undefined") {
            resizeObserver = new ResizeObserver(() => { surfacesDirty = true; });
        }
        if (typeof MutationObserver !== "undefined" && document.body) {
            mutationObserver = new MutationObserver(() => { surfacesDirty = true; });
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
