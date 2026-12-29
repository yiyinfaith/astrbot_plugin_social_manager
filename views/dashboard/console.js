// 直接操作沙盒：有桌面的显示画面，可以点击和打字；没有桌面的显示命令行

import { button, dialog, h, loading, toast } from "./ui.js?v=1.0.10-5";

// 两次截图之间等多久；刚操作过时快一些
const SLOW = 1000;
const FAST = 250;
const FAST_FOR = 3000;
const DOUBLE = 220;
const DRAG = 5;
const NOTCH = 100;
const MODIFIERS = new Set(["Control", "Shift", "Alt", "Meta", "CapsLock", "NumLock", "Process", "Dead", "Unidentified", "AltGraph"]);

/** 打开操作界面，关闭后返回。 */
export async function openConsole({ api }, target, name) {
  const holder = h("div", { class: "console" }, loading());
  const closed = new AbortController();
  const call = (path, body = {}) => api(path, { ...target, ...body });
  const shown = dialog({ title: name, width: 1240, body: holder, actions: [{ label: "关闭", value: true, kind: "primary" }], raw: ".console-screen" });
  shown.then(() => closed.abort());
  try {
    const first = await call("cua/open");
    if (!closed.signal.aborted) {
      holder.replaceChildren(...(first.mode === "desktop" ? desktop(call, first, closed.signal) : terminal(call, first)));
      holder.querySelector("[data-focus]")?.focus({ preventScroll: true });
    }
  } catch (error) {
    holder.replaceChildren(h("div", { class: "notice" }, error.message));
  }
  await shown;
}

// ---------- 桌面 ----------

function desktop(call, first, signal) {
  const picture = h("img", { alt: "沙盒桌面的画面", draggable: "false" });
  const screen = h("div", { class: "console-screen", tabindex: "0", role: "application", "aria-label": "沙盒桌面，点击后键盘输入会发到沙盒", "data-focus": "" }, picture);
  const status = h("span", { class: "muted", role: "status" });
  let seen = "";
  let queue = [];
  let sending = false;
  let timer = 0;
  let quick = 0;

  const show = (result) => {
    if (result.image) picture.src = result.image;
    seen = result.seen;
    status.textContent = "";
  };
  const later = () => {
    clearTimeout(timer);
    if (!signal.aborted) timer = setTimeout(look, Date.now() < quick ? FAST : SLOW);
  };
  const look = async () => {
    // 正在发送操作时，结果里会带上新的画面
    if (!sending && !document.hidden) {
      try {
        const result = await call("cua/screen", { seen });
        if (!sending) show(result);
      } catch (error) {
        status.textContent = error.message;
      }
    }
    later();
  };

  const flush = async () => {
    if (sending) return;
    sending = true;
    while (queue.length && !signal.aborted) {
      const actions = queue.splice(0, 50);
      try {
        show(await call("cua/input", { actions, seen }));
      } catch (error) {
        queue = [];
        toast(error.message, "error");
      }
    }
    sending = false;
    quick = Date.now() + FAST_FOR;
    later();
  };
  const act = (action) => {
    const last = queue.at(-1);
    // 还没有发出去的连续输入和滚动合成一次
    if (action.type === "type" && last?.type === "type") last.text += action.text;
    else if (action.type === "scroll" && last?.type === "scroll") {
      last.dx += action.dx;
      last.dy += action.dy;
    } else queue.push(action);
    flush();
  };

  /** 页面上的位置换算成沙盒桌面的坐标。 */
  const point = (event) => {
    const box = picture.getBoundingClientRect();
    const scale = (value, size, full) => Math.round(Math.max(0, Math.min(1, value / size)) * (full - 1));
    return { x: scale(event.clientX - box.left, box.width, picture.naturalWidth), y: scale(event.clientY - box.top, box.height, picture.naturalHeight) };
  };
  const ready = () => picture.naturalWidth > 0;

  let down = null;
  let pending = 0;
  picture.addEventListener("pointerdown", (event) => {
    screen.focus({ preventScroll: true });
    if (event.button === 1) event.preventDefault();
    if (!ready() || event.button !== 0) return;
    down = { at: point(event), x: event.clientX, y: event.clientY };
    if (event.pointerType === "mouse") picture.setPointerCapture(event.pointerId);
  });
  picture.addEventListener("pointercancel", () => (down = null));
  picture.addEventListener("pointerup", (event) => {
    const from = down;
    down = null;
    if (!from || event.button !== 0) return;
    if (Math.hypot(event.clientX - from.x, event.clientY - from.y) > DRAG) {
      const to = point(event);
      act({ type: "drag", ...from.at, to_x: to.x, to_y: to.y });
      return;
    }
    if (pending) {
      clearTimeout(pending);
      pending = 0;
      act({ type: "click", ...from.at, double: true });
      return;
    }
    // 等一下看是不是双击
    pending = setTimeout(() => {
      pending = 0;
      act({ type: "click", ...from.at });
    }, DOUBLE);
  });
  picture.addEventListener("auxclick", (event) => event.button === 1 && ready() && act({ type: "click", ...point(event), button: "middle" }));
  picture.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    down = null;
    if (ready()) act({ type: "click", ...point(event), button: "right" });
  });
  let rest = { x: 0, y: 0 };
  picture.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      if (!ready()) return;
      const unit = event.deltaMode === 1 ? NOTCH / 3 : event.deltaMode === 2 ? NOTCH * 3 : 1;
      rest = { x: rest.x + event.deltaX * unit, y: rest.y + event.deltaY * unit };
      const dx = Math.trunc(rest.x / NOTCH);
      const dy = Math.trunc(rest.y / NOTCH);
      if (!dx && !dy) return;
      rest = { x: rest.x - dx * NOTCH, y: rest.y - dy * NOTCH };
      // 沙盒里向上滚动是正数，和浏览器相反
      act({ type: "scroll", ...point(event), dx, dy: 0 - dy });
    },
    { passive: false },
  );

  const press = (...keys) => act({ type: "key", keys });
  screen.addEventListener("keydown", (event) => {
    if (event.isComposing || MODIFIERS.has(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    const held = [event.ctrlKey && "Control", event.altKey && "Alt", event.metaKey && "Meta"].filter(Boolean);
    if (event.key.length === 1 && !held.length) act({ type: "type", text: event.key });
    else press(...held, ...(event.shiftKey ? ["Shift"] : []), event.key.length === 1 ? event.key.toLowerCase() : event.key);
  });

  const text = h("input", { class: "input", type: "text", maxlength: 5000, placeholder: "输入中文或粘贴文字，按回车发送", "aria-label": "发送到沙盒的文字", autocomplete: "off" });
  const send = () => {
    if (!text.value) return;
    act({ type: "type", text: text.value });
    text.value = "";
  };
  text.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) send();
  });
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    clearTimeout(pending);
  });
  document.addEventListener("visibilitychange", () => !document.hidden && look(), { signal });
  show(first);
  later();
  return [
    screen,
    h(
      "div",
      { class: "console-bar" },
      text,
      button("发送", { iconName: "send", small: true, kind: "tonal", onclick: send }),
      button("回车", { small: true, onclick: () => press("Enter") }),
      button("退格", { small: true, onclick: () => press("Backspace") }),
      button("Esc", { small: true, onclick: () => press("Escape") }),
    ),
    h("p", { class: "muted" }, "点击画面后可以直接使用键盘。机器人也能同时操作这个桌面。", status),
  ];
}

// ---------- 命令行 ----------

function terminal(call, { cwd: home, note, seconds }) {
  let cwd = home;
  const history = [];
  let place = 0;
  const log = h("div", { class: "console-log", role: "log", "aria-label": "命令的输出", tabindex: "0" });
  const where = h("span", { class: "console-cwd" });
  const input = h("input", { class: "input code", type: "text", maxlength: 20000, spellcheck: "false", autocapitalize: "off", autocomplete: "off", "aria-label": "命令", placeholder: "输入命令，按回车执行", "data-focus": "" });
  const showPlace = () => {
    where.textContent = cwd === home ? "~" : cwd.startsWith(`${home}/`) ? `~${cwd.slice(home.length)}` : cwd;
    where.title = cwd;
  };
  const print = (kind, text) => text && log.append(h("pre", { class: kind }, text));
  const run = async () => {
    const command = input.value;
    if (!command.trim() || input.readOnly) return;
    if (history.at(-1) !== command) history.push(command);
    place = history.length;
    print("command", `${where.textContent} $ ${command}`);
    const waiting = h("pre", { class: "muted" }, "正在执行…");
    log.append(waiting);
    log.scrollTop = log.scrollHeight;
    input.value = "";
    input.readOnly = true;
    go.disabled = true;
    try {
      const result = await call("cua/run", { command, cwd });
      cwd = result.cwd || cwd;
      print("", result.stdout.replace(/\n$/, ""));
      print("bad", result.stderr.replace(/\n$/, ""));
      if (result.timeout) print("bad", `超过 ${seconds} 秒，已停止。需要更久的命令请放到后台：nohup 命令 > 输出.txt 2>&1 &`);
      else if (result.code) print("muted", `退出码 ${result.code}`);
    } catch (error) {
      print("bad", error.message);
    }
    waiting.remove();
    input.readOnly = false;
    go.disabled = false;
    showPlace();
    log.scrollTop = log.scrollHeight;
  };
  const go = button("执行", { iconName: "play", small: true, kind: "tonal", onclick: run });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "Enter") run();
    else if (event.key === "ArrowUp" || event.key === "ArrowDown") {
      event.preventDefault();
      place = Math.max(0, Math.min(history.length, place + (event.key === "ArrowUp" ? -1 : 1)));
      input.value = history[place] ?? "";
    }
  });
  showPlace();
  return [
    note && h("div", { class: "notice" }, note),
    log,
    h("div", { class: "console-bar" }, where, input, go, button("清屏", { small: true, onclick: () => log.replaceChildren() })),
    h("p", { class: "muted" }, `每条命令最多执行 ${seconds} 秒；不支持 vim、top 等需要交互的程序。`),
  ].filter(Boolean);
}
