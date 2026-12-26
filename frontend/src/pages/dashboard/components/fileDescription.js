/** Format structured per-file metadata for the dashboard. */
export function formatFileDescription(description) {
    if (!description || typeof description !== "object" || Array.isArray(description)) return "";
    const parts = [];
    const width = Number(description.width);
    const height = Number(description.height);
    if (Number.isFinite(width) && width > 0 && Number.isFinite(height) && height > 0) {
        parts.push(`${width} × ${height}`);
    }
    const duration = Number(description.duration_seconds);
    if (Number.isFinite(duration) && duration > 0) {
        const totalSeconds = Math.floor(duration);
        const hours = Math.floor(totalSeconds / 3600);
        const minutes = Math.floor((totalSeconds % 3600) / 60);
        const seconds = totalSeconds % 60;
        parts.push(hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m` : `${seconds}s`);
    }
    const pages = Number(description.pages);
    if (Number.isFinite(pages) && pages >= 0) parts.push(`${pages} pages`);
    const slides = Number(description.slides);
    if (Number.isFinite(slides) && slides > 0) parts.push(`${slides} slides`);
    const lines = Number(description.lines);
    if (Number.isFinite(lines) && lines >= 0) parts.push(`${lines.toLocaleString()} lines`);
    const averageChars = Number(description.average_chars_per_line);
    if (Number.isFinite(averageChars) && averageChars > 0) parts.push(`${Math.round(averageChars)} chars/line`);
    const format = String(description.format || "").trim();
    if (format) parts.push(format.toUpperCase());
    return parts.join(" · ");
}
