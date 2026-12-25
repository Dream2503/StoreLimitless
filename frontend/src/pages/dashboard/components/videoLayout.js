export function getVideoAspectRatio(preview) {
    if (!preview || typeof preview !== "object" || Array.isArray(preview)) return null;
    const metadata = preview.preview?.video_metadata
        ?? preview.video_metadata
        ?? preview.metadata
        ?? preview;
    const video = Array.isArray(metadata.video) ? metadata.video[0] || {} : metadata.video || {};
    const width = Number(video.width || metadata.width);
    const height = Number(video.height || metadata.height);
    return Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0
        ? width / height
        : null;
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
