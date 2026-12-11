// SPDX-License-Identifier: GPL-3.0-or-later
// themeStyle.js - Pure helpers to classify GNOME Shell surfaces as light or dark.
// Kept free of St/Clutter/Shell imports so GJS unit tests run offline.

function isChannel(value) {
    return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 255;
}

/**
 * Compute approximate relative luminance in [0, 1] from 0..255 RGB channels.
 * Returns null if `color` is missing or has invalid channel values.
 *
 * @param {object | null | undefined} color - Color object with red, green, blue (0..255).
 * @returns {number | null}
 */
export function relativeLuminance(color) {
    if (!color || typeof color !== 'object')
        return null;
    const { red, green, blue } = color;
    if (!isChannel(red) || !isChannel(green) || !isChannel(blue))
        return null;
    return (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255;
}

/**
 * Decide whether a Shell surface uses a light theme based on its painted
 * background color (`bg`) or, when transparent, its foreground text color (`fg`).
 * Defaults to false (dark) when neither color gives a usable signal.
 *
 * @param {object | null | undefined} [colors]
 * @param {object | null} [colors.bg] - Background color ({ red, green, blue, alpha }).
 * @param {object | null} [colors.fg] - Foreground color ({ red, green, blue, alpha }).
 * @returns {boolean}
 */
export function isLightSurface(colors = {}) {
    if (!colors || typeof colors !== 'object')
        return false;
    const { bg = null, fg = null } = colors;
    const bgAlpha = typeof bg?.alpha === 'number' && Number.isFinite(bg.alpha) ? bg.alpha : 0;
    if (bgAlpha >= 128) {
        const lum = relativeLuminance(bg);
        if (lum !== null)
            return lum > 0.5;
    }
    const fgAlpha = typeof fg?.alpha === 'number' && Number.isFinite(fg.alpha) ? fg.alpha : 0;
    if (fgAlpha > 0) {
        const lum = relativeLuminance(fg);
        if (lum !== null)
            return lum < 0.5;
    }
    return false;
}
