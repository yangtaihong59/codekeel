# 标志与配色

标志是字母 K：金色竖线是项目的主干，右侧两条连线接着两个节点，取自网页里的连接图。

| 文件 | 用在哪里 |
|---|---|
| `mark.svg` / `mark-dark.svg` | 单独的标志，分别用于浅色、深色背景 |
| `mark-mono.svg` | 单色标志，颜色随所在文字 |
| `logo.svg` / `logo-dark.svg` | 标志加“CodeKeel 龙骨”字样，分别用于浅色、深色背景 |
| `app-icon.svg` / `app-icon-512.png` | 带深色圆角底的应用图标 |
| `social-preview.png` | GitHub 分享图，1280×640 |
| `../../src/codekeel/web/favicon.svg` | 浏览器标签页图标，为 16 像素单独画，随系统深浅色切换 |

| 颜色 | 浅色背景 | 深色背景 |
|---|---|---|
| 主干 | `#9a6920` | `#d4a359` |
| 连线与文字 | `#1c1c1e` | `#ececef` |
| “龙骨”二字 | `#62626a` | `#9a9aa0` |
| 背景 | `#f6f6f7` | `#141416` |

- 四周至少留出一条主干的宽度。
- 小于 18 像素时用 `favicon.svg`，不要直接缩小 `mark.svg`。
- 不改主干与节点的比例；只能用一种颜色时用 `mark-mono.svg`。
- 网页标题栏里的标志写在 `src/codekeel/web/codekeel-core.js` 的 `BRAND_MARK`，改图形时两处一起改。

字样已转成路径，不需要安装字体。英文取自 IBM Plex Sans SemiBold，中文取自 Noto Sans SC SemiBold，两者均为 SIL OFL 1.1 许可。
