import {useEffect, useRef} from "react";

/**
 * A single app-wide canvas for lightweight snowfall.
 * It is mounted outside the router so folder navigation never restarts the
 * animation and it never creates one React component per snow particle.
 */
export default function WinterEffects() {
    const canvasRef = useRef(null);

    useEffect(() => {
        const canvas = canvasRef.current;
        const context = canvas?.getContext("2d", {alpha: true, desynchronized: true});
        if (!canvas || !context) return undefined;

        const motionPreference = window.matchMedia("(prefers-reduced-motion: reduce)");
        let width = 0;
        let height = 0;
        let pixelRatio = 1;
        let particles = [];
        let frameId = 0;
        let lastFrameAt = 0;
        let running = false;
        let particleColor = "rgba(255, 255, 255, 0.86)";

        const readParticleColor = () => {
            particleColor = window.getComputedStyle(document.documentElement)
                .getPropertyValue("--sl-winter-particle").trim() || "rgba(255, 255, 255, 0.86)";
        };

        const createParticle = (initialY = Math.random() * height) => {
            const depth = Math.random();
            return {
                x: Math.random() * width,
                y: initialY,
                radius: 0.55 + depth * 1.5,
                speed: 0.34 + depth * 0.92,
                wind: (Math.random() - 0.5) * 0.22,
                drift: 0.18 + Math.random() * 0.72,
                frequency: 0.00045 + Math.random() * 0.0007,
                phase: Math.random() * Math.PI * 2,
                opacity: 0.18 + depth * 0.43,
            };
        };

        const particleCount = () => {
            const isCompact = window.innerWidth <= 700;
            const cores = Number(navigator.hardwareConcurrency) || 8;
            const memory = Number(navigator.deviceMemory) || 8;
            const lowPowerDevice = cores <= 4 || memory <= 4;

            if (isCompact) return lowPowerDevice ? 18 : 28;
            return lowPowerDevice ? 38 : 72;
        };

        const resizeCanvas = () => {
            width = Math.max(1, window.innerWidth);
            height = Math.max(1, window.innerHeight);
            pixelRatio = Math.min(window.devicePixelRatio || 1, width <= 700 ? 1.25 : 1.5);

            canvas.width = Math.round(width * pixelRatio);
            canvas.height = Math.round(height * pixelRatio);
            canvas.style.width = width + "px";
            canvas.style.height = height + "px";
            context.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);

            particles = Array.from({length: particleCount()}, () => createParticle());
        };

        const render = (timestamp) => {
            if (!running) return;
            frameId = window.requestAnimationFrame(render);

            // 30fps is visually smooth for snow while avoiding needless full-screen
            // canvas work on 60/120/165Hz displays.
            if (timestamp - lastFrameAt < 1000 / 30) return;
            const delta = lastFrameAt ? Math.min(2.5, (timestamp - lastFrameAt) / (1000 / 60)) : 1;
            lastFrameAt = timestamp;

            context.clearRect(0, 0, width, height);
            context.fillStyle = particleColor;

            for (const particle of particles) {
                particle.y += particle.speed * delta;
                particle.x += particle.wind * delta
                    + Math.sin(timestamp * particle.frequency + particle.phase) * particle.drift * 0.075 * delta;

                if (particle.y - particle.radius > height) {
                    particle.y = -particle.radius;
                    particle.x = Math.random() * width;
                }
                if (particle.x < -5) particle.x = width + 4;
                else if (particle.x > width + 5) particle.x = -4;

                context.globalAlpha = particle.opacity;
                context.beginPath();
                context.arc(particle.x, particle.y, particle.radius, 0, Math.PI * 2);
                context.fill();
            }

            context.globalAlpha = 1;
        };

        const stop = () => {
            running = false;
            if (frameId) window.cancelAnimationFrame(frameId);
            frameId = 0;
            lastFrameAt = 0;
            context.clearRect(0, 0, width, height);
        };

        const start = () => {
            if (running || motionPreference.matches || document.visibilityState === "hidden") return;
            canvas.hidden = false;
            running = true;
            lastFrameAt = 0;
            frameId = window.requestAnimationFrame(render);
        };

        const handleVisibilityChange = () => {
            if (document.visibilityState === "hidden") stop();
            else start();
        };

        const handleMotionPreferenceChange = () => {
            if (motionPreference.matches) {
                stop();
                canvas.hidden = true;
            } else {
                canvas.hidden = false;
                start();
            }
        };

        readParticleColor();
        resizeCanvas();
        canvas.hidden = motionPreference.matches;

        window.addEventListener("resize", resizeCanvas, {passive: true});
        document.addEventListener("visibilitychange", handleVisibilityChange);
        if (typeof motionPreference.addEventListener === "function") {
            motionPreference.addEventListener("change", handleMotionPreferenceChange);
        } else {
            motionPreference.addListener(handleMotionPreferenceChange);
        }

        const themeObserver = typeof MutationObserver === "undefined" ? null : new MutationObserver(readParticleColor);
        themeObserver?.observe(document.documentElement, {attributes: true, attributeFilter: ["data-theme"]});

        start();

        return () => {
            stop();
            window.removeEventListener("resize", resizeCanvas);
            document.removeEventListener("visibilitychange", handleVisibilityChange);
            if (typeof motionPreference.removeEventListener === "function") {
                motionPreference.removeEventListener("change", handleMotionPreferenceChange);
            } else {
                motionPreference.removeListener(handleMotionPreferenceChange);
            }
            themeObserver?.disconnect();
        };
    }, []);

    return <canvas ref={canvasRef} className="sl-winter-snowfall" aria-hidden="true"/>;
}
