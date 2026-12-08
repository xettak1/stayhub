/**
 * Tailwind build for the Django templates (frontend/templates).
 * Replaces the in-browser Tailwind Play script. Rebuild after editing templates:
 *   npm run build:css      (or: npm run watch:css while developing)
 * The React/Vite prototype at the repo root uses its own Tailwind v4 setup.
 */
const theme = {
        darkMode: "class",
        theme: {
            extend: {
                "colors": {
                    "inverse-on-surface": "#eff1f3",
                    "surface-container-high": "#e6e8ea",
                    "surface-container": "#eceef0",
                    "on-surface-variant": "#444653",
                    "on-primary-container": "#a8b8ff",
                    "tertiary": "#611e00",
                    "on-primary-fixed": "#001453",
                    "surface-container-highest": "#e0e3e5",
                    "primary-fixed-dim": "#b8c4ff",
                    "on-tertiary": "#ffffff",
                    "surface-variant": "#e0e3e5",
                    "surface-dim": "#d8dadc",
                    "error": "#ba1a1a",
                    "outline-variant": "#c4c5d5",
                    "on-error-container": "#93000a",
                    "on-tertiary-fixed": "#380d00",
                    "on-background": "#191c1e",
                    "on-secondary": "#ffffff",
                    "inverse-primary": "#b8c4ff",
                    "tertiary-fixed-dim": "#ffb59a",
                    "on-secondary-fixed-variant": "#574500",
                    "tertiary-container": "#872d00",
                    "secondary-fixed-dim": "#e9c349",
                    "on-surface": "#191c1e",
                    "on-primary-fixed-variant": "#173bab",
                    "on-error": "#ffffff",
                    "secondary-fixed": "#ffe088",
                    "secondary": "#735c00",
                    "surface-container-low": "#f2f4f6",
                    "tertiary-fixed": "#ffdbce",
                    "primary-container": "#1e40af",
                    "surface": "#f7f9fb",
                    "inverse-surface": "#2d3133",
                    "primary": "#00288e",
                    "on-secondary-container": "#745c00",
                    "surface-container-lowest": "#ffffff",
                    "on-secondary-fixed": "#241a00",
                    "surface-tint": "#3755c3",
                    "surface-bright": "#f7f9fb",
                    "outline": "#757684",
                    "on-tertiary-container": "#ffa583",
                    "error-container": "#ffdad6",
                    "background": "#f7f9fb",
                    "primary-fixed": "#dde1ff",
                    "secondary-container": "#fed65b",
                    "on-primary": "#ffffff",
                    "on-tertiary-fixed-variant": "#802a00"
                },
                "borderRadius": {
                    "DEFAULT": "8px",
                    "lg": "12px",
                    "xl": "16px",
                    "full": "9999px"
                },
                "spacing": {
                    "margin-desktop": "40px",
                    "container-max": "1440px",
                    "unit": "8px",
                    "margin-mobile": "20px",
                    "gutter": "24px"
                },
                "fontFamily": {
                    "body-lg": ["Hanken Grotesk"],
                    "label-sm": ["Hanken Grotesk"],
                    "label-md": ["Hanken Grotesk"],
                    "headline-lg": ["Noto Serif"],
                    "body-md": ["Hanken Grotesk"],
                    "headline-xl": ["Noto Serif"],
                    "headline-md": ["Noto Serif"],
                    "headline-lg-mobile": ["Noto Serif"]
                },
                "fontSize": {
                    "body-lg": ["18px", {"lineHeight": "1.6", "fontWeight": "400"}],
                    "label-sm": ["12px", {"lineHeight": "1.2", "fontWeight": "500"}],
                    "label-md": ["14px", {"lineHeight": "1.2", "letterSpacing": "0.05em", "fontWeight": "600"}],
                    "headline-lg": ["32px", {"lineHeight": "1.3", "fontWeight": "600"}],
                    "body-md": ["16px", {"lineHeight": "1.6", "fontWeight": "400"}],
                    "headline-xl": ["48px", {"lineHeight": "1.2", "letterSpacing": "-0.02em", "fontWeight": "700"}],
                    "headline-md": ["24px", {"lineHeight": "1.4", "fontWeight": "500"}],
                    "headline-lg-mobile": ["24px", {"lineHeight": "1.3", "fontWeight": "600"}]
                }
            }
        }
    };

module.exports = {
  ...theme,
  content: [
    "./frontend/templates/**/*.html",
    "./frontend/static/frontend/js/main.js",
    "./frontend/views.py",
  ],
};
