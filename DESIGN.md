---
name: V Push
description: 值班台——深空玻璃面板、1px 描边、克制蓝只标操作与命中
colors:
  duty-blue: "#2563eb"
  duty-blue-strong: "#1d4ed8"
  duty-blue-text: "#1d4ed8"
  duty-blue-text-on-dark: "#7cb2ff"
  paper: "#f5f5f7"
  surface: "#ffffff"
  ink: "#1d1d1f"
  ink-strong: "#222c3c"
  ink-muted: "#6e6e73"
  ink-faint: "#667080"
  line: "rgba(15, 23, 42, 0.075)"
  line-strong: "rgba(15, 23, 42, 0.14)"
  danger: "#dc2626"
  success: "#3a6e4b"
  night-bg: "#0f1115"
  night-surface: "#141721"
  night-ink: "#eef1f7"
  white: "#ffffff"
  overlay-dark: "rgba(0, 0, 0, 0.55)"
  overlay-light: "rgba(255, 255, 255, 0.14)"
  overlay-light-hover: "rgba(255, 255, 255, 0.26)"
  overlay-subtle: "rgba(0, 0, 0, 0.4)"
  overlay-muted: "rgba(217, 217, 217, 0.2)"
  overlay-muted-strong: "rgba(217, 217, 217, 0.25)"
  ink-shadow: "rgba(15, 23, 42, 0.45)"
  ink-shadow-soft: "rgba(15, 23, 42, 0.18)"
typography:
  display:
    fontFamily: "SF Pro SC, SF Pro Display, PingFang SC, Helvetica Neue, Helvetica, Arial, sans-serif"
    fontSize: "30px"
    fontWeight: 600
  title:
    fontFamily: "SF Pro SC, SF Pro Display, PingFang SC, Helvetica Neue, Helvetica, Arial, sans-serif"
    fontSize: "17px"
    fontWeight: 600
  body:
    fontFamily: "SF Pro SC, SF Pro Display, PingFang SC, Helvetica Neue, Helvetica, Arial, sans-serif"
    fontSize: "15px"
    fontWeight: 400
  label:
    fontFamily: "SF Pro SC, SF Pro Display, PingFang SC, Helvetica Neue, Helvetica, Arial, sans-serif"
    fontSize: "13px"
    fontWeight: 500
  caption:
    fontFamily: "SF Pro SC, SF Pro Display, PingFang SC, Helvetica Neue, Helvetica, Arial, sans-serif"
    fontSize: "12px"
    fontWeight: 600
    letterSpacing: "1px"
  brandMark:
    fontSize: "26px"
    fontWeight: 600
  heading:
    fontSize: "28px"
    fontWeight: 600
  article:
    fontSize: "17px"
    fontWeight: 400
  articleSmall:
    fontSize: "15px"
    fontWeight: 400
  articleLarge:
    fontSize: "19px"
    fontWeight: 400
  compact:
    fontSize: "10px"
    fontWeight: 500
  micro:
    fontSize: "11px"
    fontWeight: 500
  ui:
    fontSize: "16px"
    fontWeight: 400
  toolbar:
    fontSize: "18px"
    fontWeight: 500
  section:
    fontSize: "22px"
    fontWeight: 600
  articleHeading:
    fontSize: "24px"
    fontWeight: 600
rounded:
  2xs: "6px"
  xs: "10px"
  compact: "2px"
  tag: "4px"
  thumb: "8px"
  control: "12px"
  sm: "14px"
  md: "18px"
  card: "16px"
  pill: "999px"
spacing:
  2: "8px"
  3: "12px"
  4: "16px"
  5: "20px"
  6: "24px"
components:
  button-primary:
    backgroundColor: "{colors.duty-blue}"
    textColor: "{colors.white}"
    rounded: "{rounded.control}"
    padding: "0 20px"
    height: "42px"
    typography: "{typography.body}"
  button-primary-hover:
    backgroundColor: "{colors.duty-blue-strong}"
    textColor: "{colors.white}"
    rounded: "{rounded.control}"
    height: "42px"
  button-ghost:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink-strong}"
    rounded: "{rounded.control}"
    padding: "0 16px"
    height: "44px"
    typography: "{typography.label}"
  chip:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.pill}"
    padding: "0 12px"
    height: "44px"
    typography: "{typography.label}"
  chip-selected:
    backgroundColor: "{colors.duty-blue}"
    textColor: "{colors.white}"
    rounded: "{rounded.pill}"
    padding: "0 12px"
    height: "44px"
  nav-item:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
    typography: "{typography.label}"
  nav-item-active:
    backgroundColor: "{colors.duty-blue}"
    textColor: "{colors.duty-blue-text}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
  form-control:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
    padding: "0 14px"
    height: "42px"
    typography: "{typography.body}"
  section-panel:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.card}"
    padding: "22px 22px"
---

# Design System: V Push

## Overview

**Creative North Star: "The Duty Console"**

V Push 是值班台，不是内容社区，也不是营销落地页。界面服务于通知管线：状态当场可见，失败说人话，密度优先于展示。灰底（paper）托住白面（surface），表面用 1px 描边分开，不靠投影堆层级。字用 SF Pro SC / 苹方阅读档。Duty Blue 只标操作与命中。

深色是一等公民，不是换皮彩蛋：同一套角色，只换底、字、线；实底按钮保持同一蓝值，蓝字提亮以保证对比。主内容区顶部允许低透明度蓝紫环境光，侧栏、顶栏和底栏保持不透明。

不做插画、霓虹暗色、装饰渐变铺底、为展示而展开的空白。克制是品牌，不是未完工。

**Key Characteristics:**
- 值班台气质：可靠、直接、工具感；信息密度优先
- 面板靠描边、顶部高光与柔和阴影分层
- Duty Blue 稀缺：只服务选中、主操作、焦点
- 触控一等：控件高度 42–44px，手机浏览器不降级
- 深色与浅色同构，只换色值不换哲学

## Colors

单一强调色加中性灰阶。平台品牌色（雪球、微博、X、知识星球）只给未选中图标，不抢 Duty Blue 的操作语义。

### Primary
- **Duty Blue**: 主按钮、选中胶囊、焦点描边、侧栏选中字。实底配白字。面积目标 ≤10%。
- **Duty Blue Strong**: 主按钮 hover / active，比填充更深一档。
- **Duty Blue Text**: 浅底上的蓝字与描边。深色下改用 **Duty Blue Text on Dark**，填充蓝值不变。

### Neutral
- **Paper**: 应用底、侧栏、顶栏。白面坐在它上面。
- **Surface**: 卡片、输入、未选中胶囊、幽灵按钮。
- **Ink / Ink Strong**: 正文与标题。
- **Ink Muted / Ink Faint**: 辅助说明、分组标签、占位。
- **Line / Line Strong**: 默认分隔与控件描边。
- **Night Background / Night Surface / Night Ink**: 深色同构角色。

### Semantic
- **Danger**: 破坏操作、校验失败、退出 hover。
- **Success**: 健康、绑定成功。不用来做装饰绿。
- **White**: 实底按钮与选中胶囊上的字/图标。

### Named Rules
**The Duty Blue Rule.** Duty Blue 只出现在选中、主按钮、焦点。任何一屏不超过约 10% 面积。稀缺才有效。

**The Peer Dark Rule.** `html.theme-dark` 换底/字/线，不换角色。主按钮蓝值保持；蓝字提到 Duty Blue Text on Dark。

## Typography

**Display Font:** SF Pro SC（回退 SF Pro Display / PingFang SC / Helvetica Neue）
**Body Font:** 同一套无衬线栈
**Label/Mono Font:** 标签同无衬线；等宽只用代码与原始标识（`ui-monospace`）

**Character:** 系统阅读档，中文优先。字重只有 500 与 600 两档强调，正文保持默认 Regular，不靠字重制造戏剧。

### Hierarchy
- **Display** (600, 30px): 登录字标。主壳不用。
- **Title** (600, 17px): 顶栏页名、侧栏品牌名、区块标题。
- **Body** (400, 15px): 正文、主按钮字、输入字。
- **Label** (500, 13px): 导航项、胶囊、幽灵按钮、次要操作。
- **Caption** (600, 12px, 字距约 1px): 分组标签、eyebrow、元信息。

### Named Rules
**The Reading-Size Rule.** 主壳从 Title 起跳，不把 Display 带进值班台。列表与筛选用 Label / Caption，不把标题字号铺满工具条。

## Layout

桌面是左栏 + 主列。侧栏 220px，贴顶全高，底色同 Paper，右边一条默认线。宽屏点品牌 V 可收到 68px 图标轨。≤900px 自动收成图标轨（品牌 V 不再切换，避免把窄屏轨写进偏好）。≤768px 侧栏让位，改用底栏。

顶栏高 56px，左右 24px；主列内边距 24px，窄屏 16px。内容铺满可用宽，正文可读性由帖文行宽上限管，不靠居中留白。区块间距约 18px，内部节奏走 spacing 2–5（8 / 12 / 16 / 20）。

### Financial News

- 顶层导航在“动态”之后增加独立“财经资讯”（手机底部导航显示“财经新闻”），页内分「实时资讯」「调研纪要」「财经新闻」三个页签，默认展示实时资讯；不与动态快讯共用页签。
- 实时资讯/调研纪要是管理员在后台勾选的大V消息动态流：帖子卡片样式与动态页一致（时间/大V名/正文/配图/原文链接），无限滚动加载，60 秒增量轮询——新帖攒进待读缓冲，用户在顶部时自动合并，在下方时弹胶囊提示，点击或滚回顶部再合并；带搜索与来源下拉。
- 财经新闻列表为全部未归档源全局混排（不按用户订阅圈过滤，无「我的来源」）；按发布时间倒序、以「今天 / 昨天 / M/D」日分隔线分组；文案先行（标题两行 + 摘要两行），首图缩至右侧 84px 小图（进入视口再加载）；工具条含「只看未读」实底开关（带未读计数）、来源下拉与搜索，未读多时以「全部已读」收尾。
- 未读以 `news_last_seen_at` 水位线为口径（浏览列表即推进，文章详情页不推进）；侧栏与底栏入口带未读数徽标（Duty Blue 胶囊，>99 显示 99+）。
- 全文走弹窗（非整页路由）：弹窗内显示媒体、标题、作者、时间、工具行（原文链接 + 小/标准/大三档字号切换，记忆到账号）和清洗后的正文；正文列宽上限 700px；底部上一篇 / 下一篇成对导航。正文图片通过登录后的图片 API 获取 Blob（内存缓存），不保留第三方 `src`。
- 财经新闻仅限登录后的自托管阅读，不公开、不索引、不站外分享、不全文推送。

触控目标 42–44px。桌面筛选是带字胶囊。手机（≤768px）平台/分类条是一行 7 格等宽图标角标，不是横滑 chip。

### Named Rules
**The Scan Density Rule.** 密度优先。不为展示加空、不放大选中、不让控件跳跃。选中用 Duty Blue，尺寸不变。

**The Mobile Badge Rule.** ≤768px 动态 / 广场 / 订阅的平台筛选必须是 `.icon-badge-bar`：7 等宽 44px 格，图标可见，短字 `display:none`，名称只在 `aria-label`。把角标改回带字胶囊即违规。

## Elevation & Depth

主内容区使用 `--gradient-app-ambient`。卡片使用 `--surface-card-bg`、1px 描边和 `--shadow-glass-card`。正文行只保留分隔线，避免叠加阴影或模糊。

登录卡、toast 和下拉使用更深的浮层阴影。焦点用 2px 实线 + 淡蓝环，不用大投影冒充层次。

### Shadow Vocabulary
- **xs** (`0 2px 10px rgba(15, 23, 42, 0.04)`): 浮层轻抬。深色改为更不透明的黑。
- **sm** (`0 8px 24px rgba(15, 23, 42, 0.06)`): 登录卡、下拉。
- **lg** (`0 22px 56px rgba(15, 23, 42, 0.1)`): 少用，大浮层。
- **focus-ring** (`0 0 0 3px rgba(0, 113, 227, 0.08)`): 输入焦点，配合 Duty Blue 边。

动效：`--ease-standard` 为 160ms ease。主按钮 active 下移 1px。尊重 `prefers-reduced-motion`。

### Web 控件图标与底栏反馈

- 通用控件图标统一由 `app/static/core/icons.js` 提供：`24×24` viewBox、`currentColor`、`2px` 圆角线框；展示尺寸由控件 CSS 决定。品牌、渠道和数据可视化 SVG 保持各自语义与所有权。
- 图标本身使用 `aria-hidden="true"`，按钮或链接提供中文 `aria-label`；带文字的控件保留可见文字，不把图标内容作为可访问名称。
- 移动底栏关闭原生矩形 tap highlight。点击时显示一次 `42px` 圆形淡蓝反馈，采用 `220ms` 透明度淡入淡出；动画结束后背景透明，只保留当前入口的蓝色 `2.4px` 线框。`prefers-reduced-motion: reduce` 时只保留 `80ms` 透明度反馈。
- 选中态不改变底栏入口尺寸、位置或布局，反馈层不可阻塞点击，重复点击可重新触发反馈。

### Named Rules
**悬停反馈** 支持悬停的设备可提亮卡片顶边。列表行只改变底色。

## Shapes

控件 12px（control），卡片 16px（card），胶囊与头像 999px（pill）。中间档 6 / 10 / 14 / 18 给图标钮、小组件、软角容器。边是 1px 实线，不虚线、不双描、不厚边框当装饰。

选中胶囊变实底，圆角不变。侧栏项圆角 10px，不做成胶囊。

### Named Rules
**The Quiet Corner Rule.** 卡片偏圆、控件中圆、筛选全圆。不要把三种轮廓用在同一角色上。

## Components

克制且可扫。密度优先，选中态用 Duty Blue，不放大、不跳跃。

### Buttons
- **Shape:** 控件圆角（12px），高 42px（主）或至少 44px（幽灵）。
- **Primary:** Duty Blue 实底，白字 15px / 600，左右 20px。Hover / active 用 Duty Blue Strong；active 下移 1px。
- **Ghost:** Surface 底 + 强描边，Ink Strong，13px。Hover 加深描边，不填蓝。危险幽灵用 Danger 字与淡红边。

### Chips
- **Desktop:** 平台筛选按钮高 36px，圆角 12px，图标配短字。快捷筛选高 38px。选中态使用 `.tl-pill.selected`，悬停和键盘聚焦时保持蓝底白字。
- **Mobile ≤768px:** 同一套控件收成角标：等宽格、只露图标、圆角改控件档（12px）。筛选/星标同样藏字。
- **State:** Hover 描边与字变 Duty Blue Text。Selected 实底 Duty Blue、图标反白。

### Cards / Containers
- **Corner Style:** 卡片圆角（16px）。
- **Background:** Surface，坐在 Paper 上。
- **Shadow Strategy:** 无。见 Flat-By-Default。
- **Border:** 默认 1px 线。
- **Internal Padding:** 22px。

### Inputs / Fields
- **Style:** Surface，强描边，控件圆角，高 42px，左右 14px，正文 15px。
- **Focus:** 边改 Duty Blue Text + focus-ring。
- **Error / Disabled:** 错误用 Danger 说明，贴在字段下；禁用降不透明度，不改形状。

### Navigation
- **Desktop:** 侧栏项透明底，13px，hover 极淡蓝底，active 用 accent-soft 底 + Duty Blue Text，字重 600。分组标签 Caption。
- **Slim / ≤900px:** 图标轨，标签隐藏。
- **Mobile ≤768px:** 底栏只显示动态、财经新闻（按权限）、广场、个人设置和更多（管理员）的图标；图标等宽排列，触控区至少 48px。可见中文仅保留为 `aria-label` / `title`，当前项使用 Duty Blue，浅色/深色主题分别跟随对应 token。
- **Bottom navigation motion:** 当前入口的稳定态不使用半透明矩形或胶囊背景；只用蓝色加粗线框表达命中，点击反馈结束后不保留淡蓝背景。
- **Theme switcher:** 无边小图标钮，选中淡蓝底 + Duty Blue Text。

### Timeline filters (signature)
桌面：平台胶囊横排，图标+短字。手机：必须进 `.icon-badge-bar` 角标坞，与广场 / 订阅同一套。特别关注 / 次要大V 仍在漏斗里，开态走 Duty Blue。筛选状态必须和列表一致：点选立刻改控件，请求失败则回滚。列表左右滑可切相邻平台，不代替角标。

## Do's and Don'ts

### Do:
- **Do** 用描边和 Paper / Surface 分层，卡片用轻阴影，壳层保持平面。
- **Do** 把 Duty Blue 留给选中、主按钮、焦点；平台色只给未选中图标。
- **Do** 常规控件保持 42–44px，桌面紧凑筛选除外，选中不改尺寸。
- **Do** 把深色写成同构角色：换值，不换形状或阴影策略。
- **Do** 让失败、加载、空态当场可见，文案说人话。

### Don't:
- **Don't** 做营销落地页、插画、霓虹暗色、装饰渐变铺主壳。
- **Don't** 把登录页径向浅蓝带进侧栏或动态流。
- **Don't** 用第二套强调色（紫、橙、渐变）表示「选中」。
- **Don't** 同一筛选条件用三种控件各说一遍还不互相同步。
- **Don't** 为了好看加大字号或留白，把值班台做成展示页。
- **Don't** 把手机平台分类改成带字胶囊或横滑 chip。角标是产品约定，不是未完成态。
