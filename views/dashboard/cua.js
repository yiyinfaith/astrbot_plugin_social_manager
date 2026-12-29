// 沙盒：群和私聊里的状态与文件，价格，全局设置里的运行、存储和记录

import { stamp } from "./billing.js?v=1.0.10-7";
import { openConsole } from "./console.js?v=1.0.10-7";
import { busy, button, confirm, dialog, empty, failed, h, icon, loading, number, row, select, toast, toggle } from "./ui.js?v=1.0.10-7";

const POLL = 2000;

function sizeText(size) {
  let value = size;
  for (const unit of ["B", "KiB", "MiB"]) {
    if (value < 1024) return `${unit === "B" ? value : value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(2)} GiB`;
}

const when = (seconds) => (seconds ? stamp(seconds) : "没有");
const whoText = (who) => `${who.chat ? "私聊" : "群"} ${who.name ? `${who.name}（${who.id}）` : who.id}`;

async function attempt(btn, task) {
  let result;
  await busy(btn, async () => {
    try {
      result = await task();
    } catch (error) {
      toast(error.message, "error");
    }
  });
  return result;
}

function tile(label, value, small) {
  return h("div", { class: "stat-tile" }, h("span", {}, label), h("strong", {}, value, small && h("em", {}, small)));
}

/** 用了多少；超出时变红。 */
function meter(used, total, label) {
  const share = total ? Math.min(1, used / total) : 0;
  return h(
    "div",
    { class: `meter${used > total ? " over" : ""}`, role: "meter", "aria-label": label, "aria-valuemin": "0", "aria-valuemax": String(total), "aria-valuenow": String(Math.min(used, total)) },
    h("i", { style: `width:${(share * 100).toFixed(1)}%` }),
  );
}

// ---------- 会话 ----------

/** 一组会话的沙盒。ctx：api、upload、download；scope 为空对象时是全部会话。 */
export function sandboxBox(ctx, scope) {
  const { api } = ctx;
  const box = h("div", { class: "stat-box" }, loading());
  const everything = !scope.platform_id;
  const opened = new Set();
  let timer = 0;

  async function load() {
    clearTimeout(timer);
    let found;
    try {
      found = await api("cua/sessions", scope);
    } catch (error) {
      box.replaceChildren(failed(error, load));
      return;
    }
    const { sessions, problem, total } = found;
    const single = sessions.length === 1 && !everything;
    box.replaceChildren(
      ...[
        problem && h("div", { class: "notice" }, problem),
        ...sessions.map((item) => session(item, single)),
        !sessions.length && empty("还没有会话用过沙盒"),
        total > sessions.length && h("p", { class: "muted" }, `只显示最近的 ${sessions.length} 个，共 ${total} 个`),
      ].filter(Boolean),
    );
    if (sessions.some((x) => x.busy)) timer = setTimeout(() => box.isConnected && load(), POLL);
  }

  function session(item, single) {
    if (single) return panel(item, true);
    const name = everything ? `${whoText(item.who)}${item.part ? `，成员 ${item.part}` : ""}` : item.part ? `成员 ${item.part}` : "整个群";
    const holder = h("div", {});
    const el = h(
      "details",
      { class: "prompt sandbox" },
      h("summary", {}, icon("chevron", 16), h("span", { title: item.umo }, name), h("span", { class: `badge${item.error || item.over ? " warn" : ""}` }, item.busy ? "处理中" : item.state_label), h("span", { class: "spacer" }), h("span", { class: "muted" }, item.files ? sizeText(item.logical) : "没有文件")),
      holder,
    );
    el.open = opened.has(item.umo);
    const draw = () => el.open && !holder.firstChild && holder.append(panel(item, false));
    el.addEventListener("toggle", () => {
      if (el.open) opened.add(item.umo);
      else opened.delete(item.umo);
      draw();
    });
    draw();
    return el;
  }

  function panel(first, single) {
    const el = h("div", { class: "sandbox-panel" });
    let item = first;

    const act = async (btn, action) => {
      const result = await attempt(btn, () => api("cua/action", { ...scope, umo: item.umo, action }));
      if (result) toast(result.message);
      load();
    };
    const operate = (label, action, { ask, ...options } = {}) => {
      const btn = button(label, {
        small: true,
        disabled: item.busy,
        ...options,
        onclick: async () => {
          if (ask && !(await confirm(...ask))) return;
          await act(btn, action);
        },
      });
      return btn;
    };

    const container = () => {
      const { state, attached } = item;
      if (!state) return [operate("启动", "start", { iconName: "play", kind: "tonal" })];
      const rebuild = operate("重建", "rebuild", { iconName: "refresh", ask: ["重建沙盒？", "沙盒里还没保存的改动会丢失，新沙盒从上次保存的文件开始。", "重建", true] });
      if (!attached) return [operate("重新连接", "start", { iconName: "play", kind: "tonal" }), rebuild];
      const recycle = item.over
        ? operate("回收", "force", { iconName: "exit", ask: ["回收沙盒？", `有 ${item.skipped_count} 个文件超出容量没有保存，回收后会丢失。`, "仍然回收", true] })
        : operate("回收", "recycle", { iconName: "exit", title: "保存文件后删除沙盒，下次使用时重新创建" });
      if (state === "paused") return [operate("启动", "start", { iconName: "play", kind: "tonal" }), recycle, rebuild];
      const label = item.desktop ? "操作桌面" : "命令行";
      const open = button(label, {
        iconName: "desktop",
        small: true,
        kind: "tonal",
        disabled: item.busy,
        onclick: async () => {
          await openConsole(ctx, { ...scope, umo: item.umo }, `${label} · ${whoText(item.who)}${item.part ? `，成员 ${item.part}` : ""}`);
          load();
        },
      });
      return [open, operate("停止", "stop", { iconName: "pause", title: "保存文件后暂停运行；停止期间不计时长，但仍占用内存" }), operate("重启", "restart", { iconName: "undo", title: "保存文件后换一个新沙盒" }), recycle, rebuild];
    };

    const files = () => {
      const running = item.state === "running" && item.attached;
      const browse = button("文件", { iconName: "search", small: true, kind: "tonal", onclick: async () => { await browseFiles(ctx, scope, item); load(); } });
      const own = button("单独设置", {
        iconName: "sliders",
        small: true,
        onclick: async () => {
          if (await editOverride(api, scope, item)) load();
        },
      });
      return [
        browse,
        running && operate("立即保存", "save", { iconName: "check" }),
        item.files > 0 && operate("恢复", "restore", { iconName: "undo", ask: ["把已保存的文件写回沙盒？", "同名的文件会被覆盖，损坏的文件会跳过；沙盒没有运行时会先启动。", "恢复"] }),
        // 只有一个会话的群和私聊，用下面的「沙盒设置」就够了
        (!single || Object.keys(item.override).length > 0) && own,
        h("span", { class: "spacer" }),
        item.files > 0 && operate("清空文件", "clear", { iconName: "trash", kind: "text-danger", ask: ["清空已保存的文件？", `会删除沙盒和 ${item.files} 个已保存的文件，不能恢复；这个会话的设置保留。`, "清空", true] }),
        (item.files > 0 || item.state || Object.keys(item.override).length > 0) && operate("删除全部数据", "delete", { iconName: "trash", kind: "text-danger", ask: ["删除这个会话的全部沙盒数据？", "会删除沙盒、已保存的文件和单独的设置，不能恢复；收费记录保留。", "删除", true] }),
      ].filter(Boolean);
    };

    const used = Math.max(item.logical, item.over ? item.seen : 0);
    const notes = [
      item.state && !item.attached && "上次的沙盒还没有连上，里面可能有没保存的文件。后台会继续重试；连不上时可以重建。",
      item.error && `${when(item.error_at)} 保存失败：${item.error}`,
      item.over && `有 ${item.skipped_count} 个文件超出容量没有保存：${item.skipped.slice(0, 3).map((x) => x[0]).join("、")}${item.skipped_count > 3 ? " 等" : ""}`,
      !item.enabled && "没有开放沙盒，对话里不能使用；已保存的文件仍会按保留天数清理。",
    ].filter(Boolean);
    el.replaceChildren(
      ...notes.map((text) => h("div", { class: "notice" }, text)),
      h(
        "div",
        { class: "stat-tiles" },
        tile("状态", item.busy ? "处理中" : item.state_label),
        tile("文件", item.files, "个"),
        tile("占用", sizeText(used), `/ ${sizeText(item.quota)}`),
        tile("本月消费", item.spent),
      ),
      meter(used, item.quota, "文件占用"),
      h(
        "p",
        { class: "muted sandbox-facts" },
        [
          `最后使用：${when(item.active_at)}`,
          `上次保存：${when(item.saved_at)}`,
          item.forever ? "永久保留" : item.expires_at ? `${stamp(item.expires_at)} 后清理文件` : `停用 ${item.keep_days} 天后清理文件`,
          item.physical !== item.logical && item.physical && `压缩去重后 ${sizeText(item.physical)}`,
        ]
          .filter(Boolean)
          .join("　"),
      ),
      h("div", { class: "stat-tools" }, h("span", { class: "tool-label" }, "沙盒"), container()),
      h("div", { class: "stat-tools" }, h("span", { class: "tool-label" }, "数据"), files()),
    );
    return el;
  }

  load();
  const reload = button("刷新", { iconName: "refresh", small: true, onclick: () => busy(reload, load) });
  const records = !everything && button("记录", { iconName: "clock", small: true, onclick: () => showRecords(api, scope) });
  return [box, h("div", { class: "stat-tools sandbox-foot" }, h("span", { class: "spacer" }), records, reload)];
}

/** 单独设置一个会话；留空的项跟随群或私聊。 */
async function editOverride(api, scope, item) {
  const own = item.override;
  const choice = (key, on, off) => {
    const options = [{ value: "", label: "跟随" }, { value: "yes", label: on }, { value: "no", label: off }];
    let value = own[key] === undefined ? "" : own[key] ? "yes" : "no";
    const el = select(options, value, (next) => (value = next), { label: on, width: 140 });
    return { el, read: () => (value ? value === "yes" : undefined) };
  };
  const text = (key, label) => {
    const el = h("input", { class: "input", type: "text", inputmode: "decimal", maxlength: 10, placeholder: "留空则跟随", "aria-label": label, style: "width:140px" });
    el.value = own[key] ?? "";
    return { el, read: () => (el.value.trim() ? Number(el.value) : undefined) };
  };
  const fields = { enabled: choice("enabled", "允许", "不允许"), quota: text("quota", "文件容量"), keep_days: text("keep_days", "文件保留天数"), forever: choice("forever", "永久", "按天数") };
  const body = [
    row("允许使用沙盒", null, fields.enabled.el),
    row("文件容量", "单位 GiB", fields.quota.el),
    row("文件保留天数", "多久没有使用后删除", fields.keep_days.el),
    row("永久保留", null, fields.forever.el),
  ];
  for (;;) {
    const ok = await dialog({ title: "单独设置这个会话", body, width: 480, actions: [{ label: "取消", value: false }, { label: "保存", value: true, kind: "primary" }] });
    if (!ok) return false;
    const override = Object.fromEntries(Object.entries(fields).map(([key, field]) => [key, field.read()]).filter(([, value]) => value !== undefined));
    const { quota, keep_days: days } = override;
    if ((quota !== undefined && !(quota >= 0.01 && quota <= 10000)) || (days !== undefined && !(Number.isInteger(days) && days >= 1 && days <= 3650))) {
      toast("容量应在 0.01～10000 之间，天数应为 1～3650 的整数", "error");
      continue;
    }
    try {
      await api("cua/override", { ...scope, umo: item.umo, override });
      toast("已保存");
      return true;
    } catch (error) {
      toast(error.message, "error");
    }
  }
}

/** 已保存的文件：进入文件夹、上传和下载。 */
async function browseFiles(ctx, scope, item) {
  const { api } = ctx;
  const target = { ...scope, umo: item.umo };
  const list = h("div", { class: "file-list" }, loading());
  const path = h("div", { class: "file-path" });
  let folder = "";

  const load = async (next = folder) => {
    let found;
    try {
      found = await api("cua/files", { ...target, folder: next });
    } catch (error) {
      list.replaceChildren(failed(error, () => load(next)));
      return;
    }
    folder = found.folder;
    const parts = folder ? folder.split("/") : [];
    path.replaceChildren(
      ...["主目录", ...parts].flatMap((name, i, all) => [
        i > 0 && h("span", { class: "muted" }, "/"),
        i === all.length - 1 ? h("span", {}, name) : h("button", { type: "button", class: "link", onclick: () => load(parts.slice(0, i).join("/")) }, name),
      ]).filter(Boolean),
    );
    list.replaceChildren(
      ...(found.files.length ? found.files.map(file) : [empty(folder ? "文件夹是空的" : "还没有保存过文件")]),
      ...(found.total > found.files.length ? [h("p", { class: "muted" }, `只显示前 ${found.files.length} 项，共 ${found.total} 项`)] : []),
    );
  };

  const file = (x) => {
    const full = folder ? `${folder}/${x.name}` : x.name;
    const isFolder = x.kind === "d";
    const get = x.kind === "f" && button("", { iconName: "download", small: true, title: `下载 ${x.name}`, onclick: () => attempt(get, () => ctx.download("cua/download", { ...target, path: full }, x.name)) });
    return h(
      "div",
      { class: "file" },
      isFolder ? h("button", { type: "button", class: "link", onclick: () => load(full) }, `${x.name}/`) : h("span", { title: x.target ? `指向 ${x.target}` : x.name }, x.name),
      h("span", { class: "muted" }, isFolder ? `${x.files} 个文件，${sizeText(x.size)}` : x.kind === "f" ? sizeText(x.size) : "链接"),
      h("span", { class: "muted file-time" }, stamp(x.mtime)),
      get || h("span", {}),
    );
  };

  const pick = h("input", { type: "file", class: "sr-only", tabIndex: -1, "aria-hidden": "true" });
  const add = button("上传到这里", { iconName: "upload", small: true, kind: "tonal", onclick: () => pick.click() });
  pick.addEventListener("change", async () => {
    const [chosen] = pick.files;
    if (!chosen) return;
    const done = await attempt(add, async () => {
      const { token } = await ctx.upload("cua/upload", chosen);
      return api("cua/put", { ...target, folder, name: chosen.name, token });
    });
    pick.value = "";
    if (!done) return;
    toast("已上传");
    await load();
  });
  load("");
  await dialog({
    title: "已保存的文件",
    width: 680,
    body: [h("div", { class: "stat-tools" }, path, h("span", { class: "spacer" }), add, pick), list, h("p", { class: "muted" }, "沙盒运行时，最近的改动要到下次保存后才会出现在这里。")],
    actions: [{ label: "关闭", value: true, kind: "primary" }],
  });
}

// ---------- 记录 ----------

function table(titles, rows) {
  return h("div", { class: "table-scroll" }, h("table", { class: "records" }, h("thead", {}, h("tr", {}, titles.map((x) => h("th", { scope: "col" }, x)))), h("tbody", {}, rows.map((cells) => h("tr", {}, cells.map((x) => h("td", {}, x)))))));
}

/** 运行记录、错误和收费记录；onrefund 为空时不显示退款。 */
function recordList(api, scope, kind, onrefund) {
  const holder = h("div", {}, loading());
  let page = 1;
  const draw = async () => {
    let result;
    try {
      result = await api(kind === "bills" ? "cua/bills" : "cua/events", { ...scope, page, errors: kind === "errors" });
    } catch (error) {
      holder.replaceChildren(failed(error, draw));
      return;
    }
    const all = !scope.platform_id;
    const rows =
      kind === "bills"
        ? result.rows.map((x) => [x.day, all && whoText(x), x.kind, x.units, x.amount, x.refunded === "0" ? "" : x.refunded, onrefund && (x.left === "0" ? "" : h("button", { type: "button", class: "link", onclick: async () => (await onrefund(x)) && draw() }, "退款"))])
        : result.rows.map((x) => [stamp(x.time), all && (x.who ? whoText(x.who) : ""), h("span", { class: x.level === "info" ? "record-text" : "record-text bad" }, x.text)]);
    const titles = kind === "bills" ? ["日期", all && "会话", "项目", "用量", "收费", "已退款", onrefund && ""] : ["时间", all && "会话", "内容"];
    const keep = titles.map((x) => x !== false && x !== undefined);
    const pages = Math.ceil(result.total / result.page_size);
    const turn = (step) => () => {
      page += step;
      draw();
    };
    holder.replaceChildren(
      rows.length ? table(titles.filter((_, i) => keep[i]), rows.map((cells) => cells.filter((_, i) => keep[i]))) : empty({ bills: "还没有收费", errors: "没有错误", events: "还没有记录" }[kind]),
      pages > 1 ? h("div", { class: "pager" }, button("上一页", { small: true, disabled: page <= 1, onclick: turn(-1) }), h("span", { class: "muted" }, `${page} / ${pages}，共 ${result.total} 条`), button("下一页", { small: true, disabled: page >= pages, onclick: turn(1) })) : "",
    );
  };
  draw();
  return holder;
}

function segmented(options, value, onchange, label) {
  const holder = h("div", { class: "segmented", role: "group", "aria-label": label });
  const draw = (current) =>
    holder.replaceChildren(
      ...Object.entries(options).map(([key, text]) =>
        h("button", { type: "button", class: key === current ? "active" : "", "aria-pressed": String(key === current), onclick: () => key !== current && (draw(key), onchange(key)) }, text),
      ),
    );
  draw(value);
  return holder;
}

const RECORDS = { events: "运行", errors: "错误", bills: "收费" };

function showRecords(api, scope) {
  const list = h("div", { class: "record-box" }, recordList(api, scope, "events"));
  const bar = segmented(RECORDS, "events", (kind) => list.replaceChildren(recordList(api, scope, kind)), "记录的种类");
  return dialog({ title: "沙盒记录", width: 820, body: [h("div", { class: "stat-tools" }, bar), list], actions: [{ label: "关闭", value: true, kind: "primary" }] });
}

async function refund(api, bill) {
  const amount = h("input", { class: "input", type: "text", inputmode: "decimal", maxlength: 20, "aria-label": "退款金额" });
  amount.value = bill.left;
  const note = h("input", { class: "input", type: "text", maxlength: 50, placeholder: "选填，会显示在充值记录里", "aria-label": "备注" });
  const field = (label, control) => h("div", { class: "field" }, h("span", { class: "config-title" }, label), control);
  const body = [h("p", {}, `${whoText(bill)}，${bill.day} 的${bill.kind}收费 ${bill.amount}，最多可退 ${bill.left}。`), field("退款金额", amount), field("备注", note)];
  for (;;) {
    if (!(await dialog({ title: "退款", body, actions: [{ label: "取消", value: false }, { label: "退款", value: true, kind: "primary" }] }))) return false;
    try {
      const { balance } = await api("cua/refund", { key: bill.key, amount: amount.value.trim(), note: note.value });
      toast(`已退款，现在的余额是 ${balance}`);
      return true;
    } catch (error) {
      toast(error.message, "error");
    }
  }
}

// ---------- 群和私聊的设置 ----------

export function sandboxBody(data, set, update, redraw) {
  return [
    row("允许使用沙盒", "关闭后不向大模型提供沙盒工具，运行中的沙盒保存后回收，文件保留", toggle(data.enabled, set("enabled"), "允许使用沙盒")),
    row("文件容量", "超出部分不保存，并停止写入和上传；不限制沙盒内的磁盘用量", number(data.quota, set("quota"), { min: 0.01, max: 10000, step: 0.01, label: "文件容量", suffix: "GiB" })),
    row(
      "永久保留文件",
      null,
      toggle(
        data.forever,
        (value) => {
          set("forever")(value);
          redraw();
        },
        "永久保留文件",
      ),
    ),
    !data.forever && row("文件保留天数", "超过该时间未使用时，删除已保存的文件", number(data.keep_days, set("keep_days"), { min: 1, max: 3650, label: "文件保留天数", suffix: "天" })),
  ];
}

// ---------- 全局设置 ----------

/** 全局设置里的几张卡片；ctx：api、upload、download、saved（已保存的设置）。 */
export function sandboxSettings(ctx, draft, set, section, redraw) {
  const whole = (key, title, hint, min, max, suffix, step = 1) => row(title, hint, number(draft[key], set(key), { min, max, step, label: title, suffix }));
  const basic = section(
    "沙盒",
    "接管 AstrBot 自带的沙盒（CUA、Shipyard Neo、Shipyard）：每个会话的文件单独保存，沙盒回收后仍然保留，下次使用时恢复",
    row(
      "启用沙盒管理",
      "只管理 AstrBot 配置里使用沙盒的会话；关闭后恢复 AstrBot 原来的行为，已保存的文件不会删除",
      toggle(
        draft.cua_enabled,
        (value) => {
          set("cua_enabled")(value);
          redraw();
        },
        "启用沙盒管理",
      ),
    ),
    ...(draft.cua_enabled
      ? [
          whole("cua_max_running", "同时运行上限", "达到上限时，先保存并回收超过 5 分钟没有操作的沙盒；没有空闲的沙盒时，提示稍后再试。已停止的沙盒也计入，0 为不限制", 0, 1000, "个"),
          whole("cua_idle_minutes", "空闲回收时间", "超过该时间没有操作时，保存文件并回收沙盒；代替 AstrBot 里的空闲时间", 5, 10080, "分钟"),
          whole("cua_sync_minutes", "自动保存间隔", "运行期间按该间隔增量保存文件", 1, 1440, "分钟"),
          whole("cua_total_gib", "总容量上限", "全部会话压缩去重后的实际占用；达到上限后不再保存新内容", 0.1, 100000, "GiB", 0.1),
          whole("cua_hold_hours", "超额保留时间", "有文件因超出容量未保存时，沙盒空闲后继续保留的时间，便于清理或调整容量；0 为一直保留", 0, 720, "小时"),
          whole("cua_cpu", "CPU 上限", "对新创建的沙盒生效，0 为默认值；Shipyard Neo 由其 Profile 决定", 0, 256, "核"),
          whole("cua_memory_mb", "内存上限", "对新创建的沙盒生效，0 为默认值；Shipyard Neo 由其 Profile 决定", 0, 1048576, "MB", 256),
          row("保存排除项", "以 / 开头的从主目录算起，可以用 * 代替一级目录；其余的匹配任意位置的名称", exclude(draft, set), { stack: true }),
        ]
      : []),
  );
  if (!draft.cua_enabled) return [basic];
  return [
    basic,
    ...(ctx.saved.cua_enabled ? [storageCard(ctx), overviewCard(ctx)] : []),
  ];
}

// ---------- 沙盒价格 ----------

const PRICES = [
  ["cua_run_price", "运行时长", "元/分钟", "不足 1 分钟按 1 分钟计算，停止和回收后不计费"],
  ["cua_create_price", "沙盒创建", "元/次", "创建成功后计费一次，创建失败不计费"],
  ["cua_store_price", "文件存储", "元/GiB·天", "每 GiB 文件存储一天的价格，最多扣至余额为 0"],
  ["cua_upload_price", "文件上传", "元/GiB", "传入沙盒的文件"],
  ["cua_download_price", "文件下载", "元/GiB", "从沙盒取出的文件，不含沙盒自身的网络流量"],
];

/** 价格管理里的「沙盒价格」；saved 是已保存的全局设置，save 收到改过的几项。 */
export function sandboxPrices(root, { saved, save, watch }) {
  let settings = saved;
  let draft = {};
  const keys = [...PRICES.map(([key]) => key), "cua_idle_charge", "cua_store_raw"];
  const reset = () => (draft = Object.fromEntries(keys.map((key) => [key, settings[key]])));
  const dirty = () => keys.some((key) => draft[key] !== settings[key]);
  const foot = h("div", { class: "card-foot" });
  const update = () => {
    foot.classList.toggle("dirty", dirty());
    for (const btn of foot.querySelectorAll("button")) btn.disabled = !dirty();
  };
  const set = (key) => (value) => {
    draft[key] = value;
    update();
  };
  const body = h("div", { class: "card-body" });
  const draw = () => {
    const [time, create, store, ...traffic] = PRICES.map(([key, title, suffix, hint]) => row(title, hint, number(draft[key], set(key), { max: 1000000, step: 0.01, label: `${title}价格`, suffix, width: 132 })));
    body.replaceChildren(
      time,
      row("空闲时间计费", "关闭时，超过 30 秒没有操作的时间不计费；开启后，运行期间全部计费", toggle(draft.cua_idle_charge, set("cua_idle_charge"), "空闲时间计费")),
      create,
      store,
      row("存储计量方式", "计算文件存储费用时使用的大小", select([{ value: "0", label: "压缩去重后大小" }, { value: "1", label: "文件原始大小" }], draft.cua_store_raw ? "1" : "0", (value) => set("cua_store_raw")(value === "1"), { label: "存储计量方式", width: 190 })),
      ...traffic,
    );
    update();
  };
  const submit = button("保存", {
    kind: "primary",
    onclick: async () => {
      if (Object.values(draft).includes(null)) return toast("有价格没有填写或超出范围，请检查标红的输入框", "error");
      await attempt(submit, async () => {
        settings = await save(draft);
        toast("已保存");
        reset();
        draw();
      });
      return update();
    },
  });
  const cancel = button("撤销", {
    onclick: () => {
      reset();
      draw();
    },
  });
  foot.append(h("span", { class: "spacer" }), cancel, submit);
  watch(() => (dirty() ? "沙盒价格" : ""));
  reset();
  draw();
  root.replaceChildren(
    ...[
      !settings.cua_enabled && h("div", { class: "notice" }, "沙盒管理没有开启，这里的价格要在「全局设置 → 沙盒」里开启后才生效"),
      h(
        "section",
        { class: "card" },
        h("header", { class: "card-head" }, h("div", {}, h("h3", {}, "沙盒价格"), h("p", {}, "仅对收费方式为「按用量」的会话生效，从余额中扣除并乘以倍率，0 为不收费；「按天」和「免费」的会话不收取沙盒费用"))),
        body,
        foot,
      ),
    ].filter(Boolean),
  );
}

/** 名称里可能有空格，所以一行一个，不用标签输入。 */
function exclude(draft, set) {
  const area = h("textarea", { class: "input code", rows: 8, spellcheck: "false", "aria-label": "保存排除项" });
  area.value = draft.cua_exclude.join("\n");
  area.addEventListener("input", () => set("cua_exclude")(area.value.split("\n").map((x) => x.trim()).filter(Boolean)));
  return area;
}

function card(title, desc, ...body) {
  return h("section", { class: "card" }, h("header", { class: "card-head" }, h("div", {}, h("h3", {}, title), h("p", {}, desc))), h("div", { class: "card-body" }, body));
}

function storageCard({ api }) {
  const box = h("div", {}, loading());
  const draw = (info) => {
    const change = button("修改", {
      kind: "tonal",
      onclick: async () => {
        const next = await editStorage(api, info);
        if (next) draw(next);
      },
    });
    const now = info.places.find((x) => x.current);
    const others = info.places.filter((x) => !x.current && x.count);
    box.replaceChildren(
      row(now.label, now.id === "local" ? "保存在插件的数据目录里" : `${info.bucket.endpoint}，${info.bucket.encrypt ? "上传前加密" : "没有加密"}`, change),
      ...others.map((x) => row(x.label, `还有 ${sizeText(x.size)} 没有搬完，后台会继续`, h("span", {}))),
      row(`已用 ${sizeText(info.physical)}`, `总容量 ${sizeText(info.budget)}`, h("div", { style: "width:220px" }, meter(info.physical, info.budget, "总容量"))),
    );
  };
  const load = async () => {
    try {
      draw(await api("cua/storage"));
    } catch (error) {
      box.replaceChildren(failed(error, load));
    }
  };
  load();
  return card("存储位置", "文件可以放在本机或兼容 S3 的存储桶；更换后，已有的文件在后台慢慢搬过去", box);
}

async function editStorage(api, info) {
  const old = info.bucket;
  const form = old ? { ...old } : { provider: "local", endpoint: "", region: "", bucket: "", access_key: "", secret_key: "", prefix: "", addressing: "自动", encrypt: true };
  const providers = Object.fromEntries(info.providers.map((x) => [x.key, x]));
  const body = h("div", { class: "bucket-form" });
  const result = h("div", {});

  const input = (key, label, { placeholder, hint, type = "text" } = {}) => {
    const el = h("input", { class: "input", type, maxlength: 500, placeholder, "aria-label": label, autocomplete: type === "password" ? "new-password" : "off", spellcheck: "false", oninput: () => (form[key] = el.value.trim()) });
    el.value = form[key];
    return h("div", { class: "field" }, h("span", { class: "config-title" }, label), el, hint && h("span", { class: "muted" }, hint));
  };
  const draw = () => {
    const kind = select(
      [{ value: "local", label: "本地" }, ...info.providers.map((x) => ({ value: x.key, label: x.label }))],
      form.provider,
      (next) => {
        const before = providers[form.provider];
        form.provider = next;
        const preset = providers[next];
        if (preset) {
          if (!form.region || form.region === before?.region) form.region = preset.region;
          Object.assign(form, { endpoint: preset.endpoint, addressing: preset.addressing });
        }
        result.replaceChildren();
        draw();
      },
      { label: "存储位置" },
    );
    const parts = [h("div", { class: "field" }, h("span", { class: "config-title" }, "存储位置"), kind)];
    const preset = providers[form.provider];
    if (preset) {
      const kept = old ? "留空则沿用已保存的" : "";
      const test = button("测试连接", {
        iconName: "link",
        small: true,
        kind: "tonal",
        onclick: async () => {
          const tested = await attempt(test, () => api("cua/storage/test", form));
          if (!tested) return;
          result.replaceChildren(
            ...tested.steps.map((x) => h("div", { class: `step${x.ok ? "" : " bad"}` }, icon(x.ok ? "check" : "close", 16), h("span", {}, x.ok ? x.label : `${x.label}：${x.error}`))),
            tested.used ? h("p", { class: "muted" }, tested.used) : "",
          );
        },
      });
      parts.push(
        input("endpoint", "接口地址（Endpoint）", { hint: preset.note || (preset.endpoint.includes("{region}") ? "{region} 会自动换成下面的地域" : "") }),
        input("region", "地域（Region）", { placeholder: preset.region }),
        input("bucket", "桶名（Bucket）"),
        input("access_key", "Access Key", { placeholder: kept }),
        input("secret_key", "Secret Key", { type: "password", placeholder: kept, hint: "加密保存在服务器上，页面不会再显示" }),
        input("prefix", "目录前缀", { placeholder: "选填，如 astrbot", hint: "多个机器人共用一个桶时用来区分" }),
        h("div", { class: "field" }, h("span", { class: "config-title" }, "桶名位置"), select(info.addressing.map((x) => ({ value: x, label: x })), form.addressing, (next) => (form.addressing = next), { label: "桶名位置" })),
        row("上传前加密", "使用 AES-256-GCM。密钥只在插件数据目录的 cua/secret.key 里，丢失后桶里的文件无法恢复，请备份整个 cua 文件夹", toggle(form.encrypt, (value) => (form.encrypt = value), "上传前加密")),
        h("div", { class: "stat-tools" }, test),
        result,
      );
    }
    body.replaceChildren(...parts);
  };
  draw();
  for (;;) {
    if (!(await dialog({ title: "修改存储位置", body, width: 560, actions: [{ label: "取消", value: false }, { label: "保存", value: true, kind: "primary" }] }))) return null;
    toast("正在检查并保存");
    try {
      const next = await api("cua/storage/save", form);
      toast("已保存");
      return next;
    } catch (error) {
      toast(error.message, "error");
    }
  }
}

function overviewCard(ctx) {
  const { api } = ctx;
  const top = h("div", { class: "stat-box" }, loading());
  const list = h("div", { class: "record-box" });
  const show = (kind) => list.replaceChildren(...(kind === "sessions" ? sandboxBox(ctx, {}) : [recordList(api, {}, kind, kind === "bills" && ((bill) => refund(api, bill)))]));
  const load = async () => {
    let info;
    try {
      info = await api("cua");
    } catch (error) {
      top.replaceChildren(failed(error, load));
      return;
    }
    const versions = Object.entries(info.versions).map(([name, value]) => `${name} ${value}`).join("，");
    top.replaceChildren(
      ...[
        ...[info.problem, ...info.notes].filter(Boolean).map((x) => h("div", { class: "notice" }, x)),
        h("div", { class: "stat-tiles" }, tile("运行中", info.running, info.paused ? `另有 ${info.paused} 个停止` : "个"), tile("有文件的会话", info.spaces, "个"), tile("文件大小", sizeText(info.logical), `${info.files} 个`), tile("本月收费", info.spent)),
        h("p", { class: "muted sandbox-facts" }, [`最近 7 天：创建 ${info.week.created} 次，回收 ${info.week.recycled} 次，出错 ${info.week.errors} 次`, versions].filter(Boolean).join("　")),
      ].filter(Boolean),
    );
  };
  load();
  show("sessions");
  const bar = segmented({ sessions: "全部会话", ...RECORDS }, "sessions", show, "查看的内容");
  return card("沙盒情况", "所有会话的沙盒、运行记录和收费记录；网页聊天等不属于群和私聊的会话在这里管理", top, h("div", { class: "stat-tools sandbox-foot" }, bar), list);
}
