// 通用组件：元素创建、图标、下拉框、开关、标签输入、时长输入、提示条和对话框

export function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") el.className = value;
    else if (key === "html") el.innerHTML = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el && key !== "list" && typeof value !== "string") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === undefined || child === null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

const PATHS = {
  groups:
    '<path d="M16 20v-1.500a4 4 0 0 0-4-4H6.500a4 4 0 0 0-4 4V20"/><circle cx="9.250" cy="7.500" r="3.500"/><path d="M21.500 20v-1.500a4 4 0 0 0-3-3.850M15.500 4.150a3.500 3.500 0 0 1 0 6.700"/>',
  contacts:
    '<circle cx="9.500" cy="8" r="3.500"/><path d="M3 20v-1.500a4 4 0 0 1 4-4h5a4 4 0 0 1 4 4V20M18.500 8v6M15.500 11h6"/>',
  chat: '<path d="M20 11.500a7.500 7.500 0 0 1-10.900 6.700L4.500 19.500l1.300-4.600A7.500 7.500 0 1 1 20 11.500z"/>',
  bot: '<rect x="4.500" y="8.500" width="15" height="11" rx="3"/><path d="M12 8.500V5M9.500 13v1.500M14.500 13v1.500M2.500 12.500v3M21.500 12.500v3"/><circle cx="12" cy="4" r="1"/>',
  pause: '<circle cx="12" cy="12" r="8.500"/><path d="M10 9v6M14 9v6"/>',
  play: '<path d="M8 5.500v13l10.500-6.500z"/>',
  exit: '<path d="M10 4H6a1.500 1.500 0 0 0-1.500 1.500v13A1.500 1.500 0 0 0 6 20h4M15 8l4 4-4 4M19 12H9.500"/>',
  sliders:
    '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  grid: '<rect x="4" y="4" width="6.500" height="6.500" rx="1.500"/><rect x="13.500" y="4" width="6.500" height="6.500" rx="1.500"/><rect x="4" y="13.500" width="6.500" height="6.500" rx="1.500"/><path d="m14 17 2 2 4-4.500"/>',
  cog: '<circle cx="12" cy="12" r="3"/><path d="M19.400 15a1.650 1.650 0 0 0 .33 1.820l.06.06a2 2 0 1 1-2.830 2.830l-.06-.06a1.650 1.650 0 0 0-2.800 1.170V21a2 2 0 0 1-4 0v-.09a1.650 1.650 0 0 0-2.890-1.080l-.06.06a2 2 0 1 1-2.830-2.830l.06-.06a1.650 1.650 0 0 0-1.170-2.800H3a2 2 0 0 1 0-4h.09a1.650 1.650 0 0 0 1.080-2.890l-.06-.06a2 2 0 1 1 2.830-2.830l.06.06a1.650 1.650 0 0 0 2.800-1.170V3a2 2 0 0 1 4 0v.09a1.650 1.650 0 0 0 2.890 1.080l.06-.06a2 2 0 1 1 2.830 2.830l-.06.06a1.650 1.650 0 0 0 1.170 2.800H21a2 2 0 0 1 0 4h-.09a1.650 1.650 0 0 0-1.510 1.200z"/>',
  megaphone: '<path d="M4 10v4h3.500l8.500 4.500v-13L7.500 10zM19 9.500a4 4 0 0 1 0 5M8 14.500V19h2.500v-3.200"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-.7 4.500M20 5v6h-6"/>',
  search: '<circle cx="11" cy="11" r="6.500"/><path d="m20 20-4.300-4.300"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  back: '<path d="M19 12H5M11 6l-6 6 6 6"/>',
  upload: '<path d="M12 16V4M7 9l5-5 5 5M4 16v3a1.500 1.500 0 0 0 1.500 1.500h13A1.500 1.500 0 0 0 20 19v-3"/>',
  link: '<path d="M10 14a4 4 0 0 0 6 .4l3-3a4 4 0 0 0-5.700-5.700l-1.200 1.200M14 10a4 4 0 0 0-6-.4l-3 3a4 4 0 0 0 5.700 5.700l1.200-1.200"/>',
  send: '<path d="M20.500 3.500 10 14M20.500 3.500 14 20.500 10 14 3.500 10z"/>',
  trash: '<path d="M4 7h16M9.500 7V4.500h5V7M6.500 7l.8 12.500h9.400L17.500 7M10 11v5M14 11v5"/>',
  undo: '<path d="M4 9h10.500a5.500 5.500 0 0 1 0 11H8M8 5 4 9l4 4"/>',
  moon: '<path d="M20 14.500A8 8 0 1 1 9.500 4a6.500 6.500 0 0 0 10.500 10.500z"/>',
  check: '<path d="m5 12.500 4.500 4.500L19 7.500"/>',
  copy: '<rect x="8.500" y="8.500" width="11.500" height="11.500" rx="2"/><path d="M15.500 8.500V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v7.500a2 2 0 0 0 2 2h2.500"/>',
  wallet: '<path d="M18.500 8V6A1.500 1.500 0 0 0 17 4.500H5.500A2 2 0 0 0 3.500 6.500v11a2 2 0 0 0 2 2h13A1.500 1.500 0 0 0 20 18V9.500A1.500 1.500 0 0 0 18.500 8h-13a2 2 0 0 1-2-1.500"/><path d="M16 13.800v.1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  download: '<path d="M12 4v12M7 11l5 5 5-5M4 20h16"/>',
  info: '<circle cx="12" cy="12" r="8.500"/><path d="M12 11v5M12 7.800v.1"/>',
  desktop: '<rect x="3.500" y="4.500" width="17" height="11.500" rx="1.500"/><path d="M12 16v3.500M8.500 19.500h7"/>',
  phone: '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 18h2"/>',
  tablet: '<rect x="4.500" y="3" width="15" height="18" rx="2"/><path d="M11 18h2"/>',
  chart: '<path d="M4 20h16M7 16.500v-5M12 16.500V6M17 16.500v-8"/>',
  clock: '<circle cx="12" cy="12" r="8.500"/><path d="M12 7v5l3.200 2"/>',
  image: '<rect x="3.500" y="5" width="17" height="14" rx="2"/><circle cx="8.500" cy="10" r="1.500"/><path d="m4 17 5-4 3.500 2.500L16 12l4.500 4"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>',
};

export function icon(name, size = 18) {
  const span = h("span", { class: "icon", "aria-hidden": "true" });
  span.innerHTML = `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${PATHS[name]}</svg>`;
  return span;
}

export function button(label, { kind = "text", iconName, onclick, title, small, disabled } = {}) {
  return h(
    "button",
    {
      type: "button",
      class: `btn ${kind}${small ? " small" : ""}${label ? "" : " icon-only"}`,
      title,
      "aria-label": label ? undefined : title,
      disabled,
      onclick,
    },
    iconName && icon(iconName, small ? 16 : 18),
    label && h("span", {}, label),
  );
}

/** 执行异步操作期间禁用按钮并显示进度，避免重复提交。 */
export async function busy(btn, task) {
  if (btn.classList.contains("busy")) return undefined;
  btn.classList.add("busy");
  btn.disabled = true;
  try {
    return await task();
  } finally {
    btn.classList.remove("busy");
    btn.disabled = false;
  }
}

// ---------- 提示条 ----------

let snackTimer = 0;

export function toast(message, kind = "success") {
  const bar = document.getElementById("snackbar");
  bar.className = `snackbar show ${kind}`;
  bar.setAttribute("role", kind === "error" ? "alert" : "status");
  bar.replaceChildren(
    h("span", { class: "snackbar-text" }, message),
    h(
      "button",
      { type: "button", "aria-label": "关闭提示", onclick: () => bar.classList.remove("show") },
      icon("close", 16),
    ),
  );
  clearTimeout(snackTimer);
  snackTimer = setTimeout(() => bar.classList.remove("show"), kind === "error" ? 6000 : 3000);
}

// ---------- 对话框 ----------

/** raw 选中的元素自己处理全部按键。 */
export function dialog({ title, body, actions, width = 440, raw }) {
  return new Promise((resolve) => {
    const before = document.activeElement;
    const finish = (value) => {
      document.removeEventListener("keydown", onKey, true);
      overlay.remove();
      if (before instanceof HTMLElement && before.isConnected) before.focus();
      resolve(value);
    };
    const onKey = (event) => {
      // 下拉框展开时按键归它，按 Esc 只收起下拉框
      if (openMenu) return;
      if (raw && event.target.closest?.(raw)) return;
      if (event.key === "Escape") {
        event.stopPropagation();
        finish(null);
      } else if (event.key === "Tab") {
        // 焦点留在对话框里
        const items = [...box.querySelectorAll("button, input, textarea")].filter((x) => !x.disabled);
        const edge = event.shiftKey ? items[0] : items.at(-1);
        if (document.activeElement === edge || !box.contains(document.activeElement)) {
          event.preventDefault();
          (event.shiftKey ? items.at(-1) : items[0])?.focus();
        }
      }
    };
    const box = h(
      "div",
      { class: "dialog", role: "dialog", "aria-modal": "true", "aria-label": title, style: `max-width:${width}px` },
      h("h3", {}, title),
      h("div", { class: "dialog-body" }, body),
      h(
        "div",
        { class: "dialog-actions" },
        actions.map(({ label, value, kind }) =>
          h(
            "button",
            {
              type: "button",
              class: `btn pill ${kind || "text"}`,
              onclick: () => finish(typeof value === "function" ? value() : value),
            },
            label,
          ),
        ),
      ),
    );
    const overlay = h("div", { class: "overlay", onmousedown: (e) => e.target === overlay && finish(null) }, box);
    document.body.append(overlay);
    document.addEventListener("keydown", onKey, true);
    (box.querySelector("input") || box.querySelector(".dialog-actions .btn:last-child"))?.focus({ preventScroll: true });
  });
}

export function confirm(title, text, label = "确定", danger = false) {
  return dialog({
    title,
    body: h("p", {}, text),
    actions: [
      { label: "取消", value: false },
      { label, value: true, kind: danger ? "danger" : "primary" },
    ],
  });
}

// ---------- 表单控件 ----------

export function toggle(checked, onchange, label) {
  const input = h("input", {
    type: "checkbox",
    role: "switch",
    "aria-label": label,
    onchange: () => onchange(input.checked),
  });
  input.checked = checked;
  return h("label", { class: "switch" }, input, h("span", { class: "track" }));
}

let openMenu = null;

function closeMenu() {
  openMenu?.();
  openMenu = null;
}
document.addEventListener("click", closeMenu);
window.addEventListener("resize", closeMenu);

/** 自绘下拉框：原生 select 隐藏保留，作为数据源。options: [{value, label}] */
export function select(options, value, onchange, { label, small, width } = {}) {
  const native = h(
    "select",
    { class: "sr-only", tabIndex: -1, "aria-hidden": "true" },
    options.map((o) => h("option", { value: String(o.value) }, o.label)),
  );
  native.value = String(value);
  const text = h("span", { class: "select-text" });
  const trigger = h(
    "button",
    { type: "button", class: "select-trigger", "aria-haspopup": "listbox", "aria-expanded": "false", "aria-label": label },
    text,
    icon("chevron", 16),
  );
  const root = h(
    "div",
    { class: `select${small ? " small" : ""}`, style: width ? `width:${width}px` : undefined },
    native,
    trigger,
  );
  const sync = () => {
    text.textContent = options[native.selectedIndex]?.label ?? "";
  };
  sync();

  const open = () => {
    closeMenu();
    let focused = Math.max(0, native.selectedIndex);
    const items = options.map((option, index) =>
      h(
        "button",
        {
          type: "button",
          role: "option",
          tabIndex: -1,
          class: index === native.selectedIndex ? "selected" : "",
          "aria-selected": String(index === native.selectedIndex),
          onmouseenter: () => mark(index),
          onclick: (event) => {
            event.stopPropagation();
            pick(index);
          },
        },
        option.label,
      ),
    );
    const menu = h("div", { class: "select-menu", role: "listbox" }, items);
    const mark = (index) => {
      items[focused]?.classList.remove("focused");
      focused = (index + items.length) % items.length;
      items[focused].classList.add("focused");
    };
    const pick = (index) => {
      closeMenu();
      trigger.focus();
      if (index === native.selectedIndex) return;
      native.selectedIndex = index;
      sync();
      onchange(options[index].value);
    };
    // 菜单挂在 body 上，避免被卡片的滚动区域裁掉
    const rect = trigger.getBoundingClientRect();
    menu.style.minWidth = `${rect.width}px`;
    menu.style.visibility = "hidden";
    document.body.append(menu);
    const below = window.innerHeight - rect.bottom;
    const height = Math.min(menu.offsetHeight, 300);
    menu.style.top = `${below < height + 12 && rect.top > below ? rect.top - height - 4 : rect.bottom + 4}px`;
    menu.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - menu.offsetWidth - 8))}px`;
    menu.style.visibility = "";
    mark(focused);
    items[focused].scrollIntoView({ block: "nearest" });
    trigger.setAttribute("aria-expanded", "true");
    root.classList.add("open");
    const onKey = (event) => {
      const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
      if (step) {
        event.preventDefault();
        mark(focused + step);
        items[focused].scrollIntoView({ block: "nearest" });
      } else if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        event.stopPropagation();
        pick(focused);
      } else if (event.key === "Escape" || event.key === "Tab") closeMenu();
    };
    // 菜单是固定定位，触发按钮被滚走时就收起来
    const onScroll = () => Math.abs(trigger.getBoundingClientRect().top - rect.top) > 2 && closeMenu();
    document.addEventListener("keydown", onKey, true);
    document.addEventListener("scroll", onScroll, true);
    openMenu = () => {
      document.removeEventListener("keydown", onKey, true);
      document.removeEventListener("scroll", onScroll, true);
      menu.remove();
      root.classList.remove("open");
      trigger.setAttribute("aria-expanded", "false");
    };
  };
  trigger.addEventListener("click", (event) => {
    event.stopPropagation();
    if (root.classList.contains("open")) closeMenu();
    else open();
  });
  return root;
}

export function number(value, onchange, { min = 0, max, step = 1, label, suffix, width = 110 } = {}) {
  const input = h("input", { type: "number", class: "input", min: String(min), step: String(step), "aria-label": label });
  if (max !== undefined) input.max = String(max);
  input.value = String(value);
  input.addEventListener("input", () => {
    const parsed = Number(input.value);
    const valid = input.value !== "" && Number.isFinite(parsed) && parsed >= min && (max === undefined || parsed <= max);
    input.classList.toggle("invalid", !valid);
    // 空值或越界也要交出去，由保存时统一提示，不能悄悄沿用旧值
    onchange(valid ? parsed : null);
  });
  return h("span", { class: "with-suffix", style: `--w:${width}px` }, input, suffix && h("span", { class: "suffix" }, suffix));
}

const UNITS = [
  { value: 1, label: "秒" },
  { value: 60, label: "分钟" },
  { value: 3600, label: "小时" },
  { value: 86400, label: "天" },
];

/** 时长输入：对外始终是秒数。 */
export function duration(seconds, onchange, { label, max = 30 * 86400, min = 0 } = {}) {
  let unit = [...UNITS].reverse().find((u) => seconds && seconds % u.value === 0)?.value ?? 60;
  const holder = h("span", { class: "duration" });
  let current = seconds;
  const draw = () => {
    holder.replaceChildren(
      number(
        current === null ? "" : current / unit,
        (v) => {
          current = v === null ? null : Math.round(v * unit);
          onchange(current);
        },
        { label, min: Math.ceil(min / unit), max: Math.floor(max / unit), width: 84 },
      ),
      select(
        UNITS,
        unit,
        (next) => {
          // 换单位时保留数字：5 分钟 → 5 小时
          if (current !== null) current = Math.min(max, Math.round((current / unit) * next));
          unit = next;
          draw();
          onchange(current);
        },
        { label: `${label}单位`, width: 84 },
      ),
    );
  };
  draw();
  return holder;
}

const TAG_LIMIT = 200;

/** 标签输入：回车、空格或逗号分隔，粘贴多个会自动拆开。 */
export function tags(values, onchange, { label, placeholder, describe } = {}) {
  let list = [...values];
  let expanded = false;
  const box = h("div", { class: "tags", onclick: (e) => e.target === box && input.focus() });
  const input = h("input", { type: "text", "aria-label": label, placeholder });
  const merged = () => [...new Set([...list, ...input.value.split(/[\s,，]+/).filter(Boolean)])];
  const commit = () => {
    const typed = input.value;
    list = merged();
    input.value = "";
    if (!typed.trim()) return;
    draw();
    onchange([...list]);
  };
  const draw = () => {
    const shown = expanded ? list : list.slice(0, TAG_LIMIT);
    const focused = document.activeElement === input;
    box.replaceChildren(
      ...shown.map((word) =>
        h(
          "span",
          { class: "tag", title: describe?.(word) || word },
          h("span", {}, word),
          h(
            "button",
            {
              type: "button",
              "aria-label": `移除 ${word}`,
              onclick: () => {
                list = list.filter((x) => x !== word);
                draw();
                onchange([...list]);
              },
            },
            icon("close", 12),
          ),
        ),
      ),
      ...(shown.length < list.length
        ? [
            h(
              "button",
              {
                type: "button",
                class: "tag more",
                onclick: () => {
                  expanded = true;
                  draw();
                },
              },
              `还有 ${list.length - shown.length} 个`,
            ),
          ]
        : []),
      input,
    );
    if (focused) input.focus();
  };
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "Enter" || event.key === "," || event.key === "，" || event.key === " ") {
      event.preventDefault();
      commit();
    } else if (event.key === "Backspace" && !input.value && list.length) {
      list = list.slice(0, -1);
      draw();
      onchange([...list]);
    }
  });
  // 没按回车也算数，直接点保存不会丢
  input.addEventListener("input", (event) => !event.isComposing && onchange(merged()));
  input.addEventListener("compositionend", () => onchange(merged()));
  input.addEventListener("paste", () => setTimeout(commit));
  input.addEventListener("blur", commit);
  draw();
  return box;
}

/** 配置行：左侧标题和说明，右侧控件；stack 为上下排列。 */
export function row(title, hint, control, { stack } = {}) {
  return h(
    "div",
    { class: `config-row${stack ? " stack" : ""}` },
    h("div", { class: "config-copy" }, h("div", { class: "config-title" }, title), hint && h("div", { class: "config-hint" }, hint)),
    h("div", { class: "config-control" }, control),
  );
}

export function empty(text, extra) {
  return h("div", { class: "empty" }, icon("info", 28), h("p", {}, text), extra);
}

/** 加载失败：显示原因，可以原地重新加载。 */
export function failed(error, retry) {
  return empty(error.message || "加载失败", button("刷新", { iconName: "refresh", kind: "tonal", onclick: retry }));
}

export function loading() {
  return h("div", { class: "loading", role: "status", "aria-label": "加载中" }, h("span", { class: "spinner" }));
}
