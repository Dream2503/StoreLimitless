export function getVideoAspectRatio(description) {
    if (description && typeof description === "object" && !Array.isArray(description)) {
        const metadata = description.metadata && typeof description.metadata === "object"
            && !Array.isArray(description.metadata) ? description.metadata : description;
        const width = Number(metadata.width);
        const height = Number(metadata.height);
        return Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0
            ? width / height
            : null;
    }
    const match = /(?:^|[^\d])(\d{2,5})\s*[×x]\s*(\d{2,5})\s*px\b/i.exec(String(description ?? ""));
    if (!match) return null;
    const width = Number(match[1]), height = Number(match[2]);
    return width > 0 && height > 0 ? width / height : null;
}

/** Fit the video to the available area; controls overlay the fitted picture. */
export const DEFAULT_VIDEO_ASPECT = 16 / 9;
export function validVideoAspect(value) {
    return Number.isFinite(value) && value > 0 ? value : DEFAULT_VIDEO_ASPECT;
}

export function videoLayout(width, height, aspect) {
    const w = Math.max(1, Number.isFinite(width) ? width : 1);
    const h = Math.max(1, Number.isFinite(height) ? height : 1);
    const ratio = validVideoAspect(aspect);
    const pictureWidth = Math.min(w, h * ratio);
    const pictureHeight = pictureWidth / ratio;
    return {
        picture: {left: (w - pictureWidth) / 2, top: (h - pictureHeight) / 2, width: pictureWidth, height: pictureHeight},
    };
}

export function inlinePlayerHeight(width, availableHeight, aspect) {
    return Math.max(1, Math.min(availableHeight, width / validVideoAspect(aspect)));
}
