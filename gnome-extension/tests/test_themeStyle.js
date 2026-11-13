// SPDX-License-Identifier: GPL-3.0-or-later
import { isLightSurface, relativeLuminance } from '../themeStyle.js';

function equal(got, want, label) {
    if (got !== want)
        throw new Error(`${label}: expected ${want}, got ${got}`);
}

function near(got, want, label, eps = 1e-6) {
    if (typeof got !== 'number' || Math.abs(got - want) > eps)
        throw new Error(`${label}: expected ~${want}, got ${got}`);
}

// relativeLuminance
equal(relativeLuminance(null), null, 'null color');
equal(relativeLuminance(undefined), null, 'undefined color');
equal(relativeLuminance({}), null, 'empty object');
equal(relativeLuminance({ red: NaN, green: 0, blue: 0 }), null, 'NaN channel');
equal(relativeLuminance({ red: -1, green: 0, blue: 0 }), null, 'negative channel');
equal(relativeLuminance({ red: 256, green: 0, blue: 0 }), null, 'out-of-range channel');
equal(relativeLuminance({ red: '255', green: 255, blue: 255 }), null, 'string channel');
near(relativeLuminance({ red: 0, green: 0, blue: 0, alpha: 255 }), 0, 'black');
near(relativeLuminance({ red: 255, green: 255, blue: 255, alpha: 255 }), 1, 'white');
near(relativeLuminance({ red: 0, green: 255, blue: 0, alpha: 255 }), 0.7152, 'pure green weight');

// isLightSurface with opaque or translucent backgrounds (alpha >= 128)
equal(isLightSurface({
    bg: { red: 30, green: 30, blue: 30, alpha: 255 },
    fg: { red: 255, green: 255, blue: 255, alpha: 255 },
}), false, 'dark bg is dark');
equal(isLightSurface({
    bg: { red: 250, green: 250, blue: 250, alpha: 245 },
    fg: { red: 30, green: 30, blue: 30, alpha: 255 },
}), true, 'light bg is light');
equal(isLightSurface({
    bg: { red: 240, green: 240, blue: 240, alpha: 128 },
    fg: { red: 255, green: 255, blue: 255, alpha: 255 },
}), true, 'semi-opaque light bg overrides fg at alpha 128');

// Transparent or subtle hover bg (alpha < 128) falls back to fg
equal(isLightSurface({
    bg: { red: 255, green: 255, blue: 255, alpha: 0 },
    fg: { red: 46, green: 52, blue: 54, alpha: 255 },
}), true, 'transparent bg + dark fg indicates light panel/menu');
equal(isLightSurface({
    bg: { red: 0, green: 0, blue: 0, alpha: 0 },
    fg: { red: 245, green: 245, blue: 245, alpha: 255 },
}), false, 'transparent bg + light fg indicates dark panel/menu');
equal(isLightSurface({
    bg: { red: 255, green: 255, blue: 255, alpha: 25 },
    fg: { red: 30, green: 30, blue: 30, alpha: 220 },
}), true, 'faint hover bg falls back to dark fg');

// Missing or fully transparent colors default safely to dark (false)
equal(isLightSurface(), false, 'missing argument defaults dark');
equal(isLightSurface(null), false, 'null argument defaults dark');
equal(isLightSurface({}), false, 'empty object defaults dark');
equal(isLightSurface({
    bg: { red: 255, green: 255, blue: 255, alpha: 0 },
    fg: { red: 0, green: 0, blue: 0, alpha: 0 },
}), false, 'zero-alpha bg and fg default dark');
equal(isLightSurface({
    bg: { red: 999, green: 0, blue: 0, alpha: 255 },
    fg: { red: 20, green: 20, blue: 20, alpha: 255 },
}), true, 'invalid bg falls back to valid fg');

console.log('[Test] Theme surface luminance and light/dark classification ✅');
