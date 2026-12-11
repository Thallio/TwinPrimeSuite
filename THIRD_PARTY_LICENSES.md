# Third-party licenses

Include this file and the `licenses/` directory in every TwinPrimeSuite release that bundles these Web Lab assets.

| Component | Version | License text | Upstream source |
| --- | --- | --- | --- |
| KaTeX JavaScript and CSS | 0.16.11 | [MIT](licenses/KaTeX-0.16.11-LICENSE.txt) | [Tagged license](https://github.com/KaTeX/KaTeX/blob/v0.16.11/LICENSE) |
| KaTeX fonts, if bundled | 0.16.11 | [SIL OFL 1.1](licenses/OFL-1.1.txt) | [KaTeX maintainer's font license explanation](https://github.com/KaTeX/KaTeX/issues/339) |
| Plotly.js | 2.35.2 | [MIT](licenses/Plotly.js-2.35.2-LICENSE.txt) | [Tagged license](https://github.com/plotly/plotly.js/blob/v2.35.2/LICENSE) |

When preparing an offline release, keep the upstream notices and any license files supplied with the exact JavaScript, CSS, and font assets you ship. Check the finished release archive for those notices, including notices for components bundled into the chosen Plotly.js build.

The OFL file includes the copyright and reserved names recorded in the pinned KaTeX package's font metadata. The release keeps the original WOFF2 files.

PRST is an external tool by Pavel Atnashev and uses George Woltman's GWnum library. Users obtain its Windows archive directly from the [official PRST release](https://github.com/patnashev/prst/releases/tag/v14.0).
