// 群聊管理里的数据统计：发言图表和排行、分析报告、群漫画，以及统计、分析、漫画的设置

import { busy, button, confirm, dialog, empty, failed, h, icon, loading, number, row, select, tags, toast, toggle } from "./ui.js?v=1.0.10-4";

const pad = (value) => String(value).padStart(2, "0");
const stamp = (seconds) => {
  const d = new Date(seconds * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const count = (value) => value.toLocaleString("zh-CN");
const shortDay = (day) => day.slice(5).replace("-", "/");
const WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const POLL_SECONDS = 3;
// 数据下面还有设置，排行和报告先只列出这么多
const RANKS_SHOWN = 10;
const REPORTS_SHOWN = 5;

const fail = (error) => toast(error.message, "error");

/** 执行一次操作，失败时提示原因；返回是否成功。 */
async function attempt(btn, task) {
  let ok = false;
  await busy(btn, async () => {
    try {
      await task();
      ok = true;
    } catch (error) {
      fail(error);
    }
  });
  return ok;
}

export const parseClock = (text) => {
  const match = String(text).trim().match(/^(\d{1,2})[:：](\d{2})$/);
  return match && match[1] < 24 && match[2] < 60 ? `${match[1].padStart(2, "0")}:${match[2]}` : null;
};

/** 选项里没有当前值时补上，免得显示成空白。 */
function withCurrent(options, value) {
  return value && options.every((x) => x.value !== value) ? [...options, { value, label: `${value}（已不可用）` }] : options;
}

function picture(url, alt) {
  const show = () => dialog({ title: alt, width: 900, body: h("img", { class: "image-large", src: url, alt }), actions: [{ label: "关闭", value: null }] });
  return h("button", { type: "button", class: "stat-picture", title: "查看大图", onclick: show }, h("img", { src: url, alt }));
}

// ---------- 发言图表 ----------

/** 刻度取整，最多 4 段。 */
function ticks(most) {
  if (most <= 4) return Array.from({ length: Math.max(most, 1) + 1 }, (_, i) => i);
  const base = 10 ** Math.floor(Math.log10(most / 4));
  const step = [1, 2, 5, 10].map((x) => x * base).find((x) => x * 4 >= most);
  return Array.from({ length: Math.ceil(most / step) + 1 }, (_, i) => i * step);
}

/** 每天的发言数。方向键可以逐天查看。 */
function dayChart(days, group = true) {
  const marks = ticks(Math.max(...days.map((x) => x.count)));
  const top = marks.at(-1);
  const tip = h("div", { class: "chart-tip", role: "status", hidden: true });
  let current = -1;
  const show = (index) => {
    columns[current]?.classList.remove("active");
    current = index;
    const item = days[index];
    tip.hidden = !item;
    if (!item) return;
    columns[index].classList.add("active");
    tip.replaceChildren(h("strong", {}, `${count(item.count)} 条`), h("span", {}, group ? `${item.day} · ${item.people} 人发言` : item.day));
    // 靠近两边时不超出图表
    const middle = ((index + 0.5) / days.length) * 100;
    tip.style.left = `${middle}%`;
    tip.style.transform = `translateX(-${middle}%)`;
  };
  const columns = days.map((item, index) =>
    h("div", { class: "chart-column", onmouseenter: () => show(index), onclick: () => show(index) }, h("i", { style: `height:${(item.count / top) * 100}%` })),
  );
  const plot = h(
    "div",
    {
      class: "chart-plot",
      tabIndex: 0,
      role: "group",
      "aria-label": "每天的发言数，用左右方向键逐天查看",
      onmouseleave: () => show(-1),
      onblur: () => show(-1),
      onfocus: () => plot.matches(":focus-visible") && show(days.length - 1),
      onkeydown: (event) => {
        const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
        if (!step) return;
        event.preventDefault();
        show(Math.min(Math.max((current < 0 ? days.length : current) + step, 0), days.length - 1));
      },
    },
    marks.map((x) => h("span", { class: "chart-line", style: `bottom:${(x / top) * 100}%` })),
    h("div", { class: "chart-columns" }, columns),
    tip,
  );
  return h(
    "figure",
    { class: "chart" },
    h("figcaption", {}, `最近 ${days.length} 天每天的发言数`),
    h("div", { class: "chart-scale", "aria-hidden": "true" }, marks.map((x) => h("span", { style: `bottom:${(x / top) * 100}%` }, count(x)))),
    plot,
    h(
      "div",
      { class: "chart-days", "aria-hidden": "true" },
      days.map((x, i) => ((days.length - 1 - i) % 7 ? null : h("span", { style: `left:${((i + 0.5) / days.length) * 100}%` }, shortDay(x.day)))),
    ),
    h(
      "div",
      { class: "sr-only" },
      h("table", {}, h("tbody", {}, days.map((x) => h("tr", {}, h("th", { scope: "row" }, x.day), h("td", {}, `${x.count} 条`), group && h("td", {}, `${x.people} 人`))))),
    ),
  );
}

const tile = (label, value, unit) => h("div", { class: "stat-tile" }, h("span", {}, label), h("strong", {}, count(value), h("em", {}, unit)));

function rankRow(item, most) {
  return h(
    "div",
    { class: "rank-row", title: item.last_at ? `最近发言 ${stamp(item.last_at)}` : undefined },
    h("span", { class: "rank-no" }, item.rank),
    h("span", { class: "rank-who" }, h("span", { class: "group-name" }, item.name || item.id), h("span", { class: "group-sub" }, [item.name && item.id, item.trend].filter(Boolean).join(" · "))),
    h("span", { class: "rank-bar", "aria-hidden": "true" }, h("i", { style: `width:${Math.max((item.count / most) * 100, 0.5)}%` })),
    h("span", { class: "rank-count" }, count(item.count)),
    h("span", { class: "rank-percent" }, item.percent ? `${item.percent}%` : "<0.1%"),
  );
}

/** 「发言数据」：图表和排行。 */
export function speechCard(editor) {
  const { api, meta, detail, platform } = editor;
  const scope = { platform_id: detail.platform_id, group_id: detail.group_id };
  let period = "total";
  let ticket = 0;
  const box = h("div", { class: "stat-box" }, loading());
  const custom = h("input", { class: "input", type: "text", maxlength: 60, placeholder: "近 14 天，或 2026-06-01 至 2026-06-07", "aria-label": "自定义时间", hidden: true });
  const image = h("div", { class: "stat-result", hidden: true });
  const chosen = () => (period === "custom" ? custom.value.trim() || "total" : period);
  custom.addEventListener("keydown", (event) => event.key === "Enter" && !event.isComposing && load());
  custom.addEventListener("change", () => load());
  const offline = !platform.online;
  const preview = button("预览图片", {
    iconName: "image",
    small: true,
    disabled: offline,
    onclick: () =>
      attempt(preview, async () => {
        const { url } = await api("stats/speech/image", { ...scope, period: chosen() });
        image.replaceChildren(picture(url, "发言榜"));
        image.hidden = false;
      }),
  });
  const send = button("发到群里", {
    iconName: "send",
    small: true,
    disabled: offline,
    onclick: async () => {
      if (await attempt(send, () => api("stats/speech/send", { ...scope, period: chosen() }))) toast("已发送");
    },
  });
  const clear = button("清空统计", {
    iconName: "trash",
    small: true,
    kind: "text-danger",
    onclick: async () => {
      if (!(await confirm("清空这个群的发言统计？", "所有人的发言数都会清零，不能恢复；分析报告保留。", "清空", true))) return;
      if (await attempt(clear, () => api("stats/speech/clear", scope))) {
        toast("已清空");
        load();
      }
    },
  });

  async function load() {
    ticket += 1;
    const mine = ticket;
    image.hidden = true;
    box.classList.add("waiting");
    let result;
    try {
      result = await api("stats/speech", { ...scope, period: chosen() });
    } catch (error) {
      if (mine !== ticket) return;
      box.classList.remove("waiting");
      if (box.querySelector(".loading")) box.replaceChildren(failed(error, () => load()));
      else fail(error);
      return;
    }
    if (mine !== ticket) return;
    box.classList.remove("waiting");
    const { chart, ranking } = result;
    clear.disabled = !result.total;
    preview.disabled = send.disabled = offline || !ranking.rows.length;
    if (!result.total) {
      box.replaceChildren(empty(editor.detail.sections.stats.config.enabled ? "还没有发言记录，群里有人说话后就会出现" : "这个群没有开启发言统计，可以在下面的「统计设置」里开启"));
      return;
    }
    const ranks = h("div", {});
    const rows = (list) => list.map((x) => rankRow(x, ranking.rows[0].count));
    const all = button(`显示前 ${ranking.rows.length} 名`, { iconName: "chevron", small: true, onclick: () => ranks.replaceChildren(...rows(ranking.rows)) });
    ranks.append(...rows(ranking.rows.slice(0, RANKS_SHOWN)), ranking.rows.length > RANKS_SHOWN ? h("div", { class: "more" }, all) : "");
    const range = ranking.from ? (ranking.from === ranking.to ? ranking.from : `${ranking.from} 至 ${ranking.to}`) : "";
    box.replaceChildren(
      h("div", { class: "stat-tiles" }, tile("今日", chart.at(-1).count, "条"), tile("昨日", chart.at(-2).count, "条"), tile("总发言", result.total, "条"), tile("发言人数", result.people, "人")),
      dayChart(chart),
      h(
        "section",
        { class: "ranks" },
        h("h4", {}, ranking.title, h("span", { class: "muted" }, [range, `${count(ranking.total)} 条`, `${count(ranking.people)} 人`].filter(Boolean).join(" · "))),
        ranking.rows.length ? ranks : h("p", { class: "muted" }, "这段时间没有人发言"),
      ),
    );
  }

  const options = [...meta.stats.periods.map((x) => ({ value: x.value, label: x.value === "total" ? "全部时间" : x.label })), { value: "custom", label: "自定义" }];
  const pick = (value) => {
    period = value;
    custom.hidden = value !== "custom";
    if (custom.hidden) load();
    else custom.focus();
  };
  load();
  return [h("div", { class: "stat-tools" }, select(options, period, pick, { label: "时间段", width: 130 }), custom, h("span", { class: "spacer" }), preview, send, clear), image, box];
}

/** 私聊的「发言数据」：只有总数和每天的图表。 */
export function chatSpeechCard(editor) {
  const { api, detail } = editor;
  const scope = { platform_id: detail.platform_id, chat_id: detail.chat_id };
  const box = h("div", { class: "stat-box" }, loading());
  const clear = button("清空统计", {
    iconName: "trash",
    small: true,
    kind: "text-danger",
    disabled: true,
    onclick: async () => {
      if (!(await confirm("清空这个私聊的发言统计？", "发言数会清零，不能恢复。", "清空", true))) return;
      if (await attempt(clear, () => api("stats/chat/clear", scope))) {
        toast("已清空");
        load();
      }
    },
  });

  async function load() {
    let result;
    try {
      result = await api("stats/chat", scope);
    } catch (error) {
      box.replaceChildren(failed(error, load));
      return;
    }
    const { chart, total } = result;
    clear.disabled = !total;
    if (!total) {
      box.replaceChildren(empty(detail.sections.chat_stats.config.enabled ? "还没有发言记录，对方私聊机器人后就会出现" : "没有开启私聊的发言统计，可以在下面的「统计设置」里开启"));
      return;
    }
    box.replaceChildren(
      h("div", { class: "stat-tiles" }, tile("今日", chart.at(-1).count, "条"), tile("昨日", chart.at(-2).count, "条"), tile("总发言", total, "条"), tile("活跃天数", result.active_days, "天")),
      dayChart(chart, false),
    );
  }

  load();
  return [box, h("div", { class: "stat-tools" }, h("span", { class: "spacer" }), clear)];
}

// ---------- 分析报告 ----------

/** 「分析报告」：开始分析、画漫画，以及以前的报告。 */
export function reportsCard(editor) {
  const { api, meta, detail, platform } = editor;
  const scope = { platform_id: detail.platform_id, group_id: detail.group_id };
  const offline = !platform.online;
  const status = h("div", { class: "stat-result", hidden: true });
  const list = h("div", { class: "report-list" }, loading());
  const opened = new Set();
  let days = detail.sections.report.config.days;
  let style = "";
  let timer = 0;
  // 已经知道的进度，变了才重画
  let shown = "";

  const start = (btn, body) =>
    attempt(btn, async () => {
      const { job } = await api("stats/run", { ...scope, ...body });
      follow(job);
    });
  const analyze = button("开始分析", { iconName: "chart", kind: "tonal", disabled: offline, onclick: () => start(analyze, { kind: "report", days }) });
  const comic = button("画漫画", {
    iconName: "image",
    kind: "tonal",
    disabled: offline,
    title: "用最近的话题画一张漫画，费用算在机器人管理员的 AIGen 账户上",
    onclick: async () => {
      if (!meta.stats.aigen) return toast("群漫画需要 AIGen 插件（astrbot_plugin_aigen），请先安装并启用", "error");
      return start(comic, { kind: "comic", style });
    },
  });

  const seen = (job) => api("stats/job", { ...scope, seen: job.id }).catch(() => {});
  const close = (job) => {
    status.hidden = true;
    shown = "";
    seen(job);
  };

  /** 按进度更新界面，没做完时过几秒再问。 */
  function follow(job) {
    clearTimeout(timer);
    const working = job && ["running", "busy"].includes(job.state);
    analyze.disabled = comic.disabled = offline || working;
    const key = job ? `${job.id}:${job.state}` : "";
    const waiting = shown.endsWith(":running") || shown.endsWith(":busy");
    if (key !== shown) draw(job, waiting);
    shown = key;
    if (working) timer = setTimeout(poll, POLL_SECONDS * 1000);
  }

  function draw(job, waiting) {
    status.hidden = !job;
    if (!job) {
      // 指令或定时发起的分析做完了
      if (waiting) load();
      return;
    }
    if (job.state === "running" || job.state === "busy") {
      const text = job.state === "busy" ? `这个群${job.error}` : job.kind === "comic" ? "正在画漫画" : "正在分析";
      status.replaceChildren(h("p", { class: "notice working" }, h("span", { class: "spinner" }), `${text}，需要几分钟，可以离开这个页面`));
    } else if (job.state === "failed") {
      status.replaceChildren(h("p", { class: "notice" }, h("span", {}, `没有完成：${job.error}`), h("span", { class: "spacer" }), button("", { iconName: "close", small: true, title: "关闭", onclick: () => close(job) })));
    } else if (job.kind === "comic") {
      const send = button("发到群里", {
        iconName: "send",
        small: true,
        onclick: async () => {
          if (await attempt(send, () => api("stats/comic/send", { ...scope, id: job.id }))) toast("已发送");
        },
      });
      status.replaceChildren(h("div", { class: "stat-tools" }, h("strong", {}, "群漫画"), h("span", { class: "spacer" }), send, button("关闭", { small: true, onclick: () => close(job) })), picture(job.url, "群漫画"));
    } else {
      status.hidden = true;
      seen(job);
      toast("分析完成");
      load(true);
    }
  }

  async function poll() {
    // 已经切到别的群或别的页签
    if (!list.isConnected) return;
    try {
      const { job } = await api("stats/job", scope);
      if (list.isConnected) follow(job);
    } catch {
      timer = setTimeout(poll, POLL_SECONDS * 4000);
    }
  }

  async function load(newest = false) {
    try {
      const { reports, job } = await api("stats/reports", scope);
      if (newest && reports.length) opened.add(reports[0].id);
      drawList(reports);
      if (!newest) follow(job);
    } catch (error) {
      list.replaceChildren(failed(error, () => load()));
    }
  }

  function drawList(reports) {
    if (!reports.length) return list.replaceChildren(empty("还没有分析报告"));
    const rest = reports.slice(REPORTS_SHOWN);
    const more = h("div", { class: "more" }, button(`显示其余 ${rest.length} 份`, { iconName: "chevron", small: true, onclick: () => more.replaceWith(...rest.map(item)) }));
    return list.replaceChildren(...reports.slice(0, REPORTS_SHOWN).map(item), rest.length ? more : "");
  }

  function item(report) {
    const el = h("div", { class: "price-item" });
    const redraw = () => {
      const on = opened.has(report.id);
      el.classList.toggle("open", on);
      el.replaceChildren(
        h(
          "button",
          {
            type: "button",
            class: "price-head report-head",
            "aria-expanded": String(on),
            onclick: () => {
              if (on) opened.delete(report.id);
              else opened.add(report.id);
              redraw();
            },
          },
          h(
            "span",
            { class: "group-copy" },
            h("span", { class: "group-name" }, stamp(report.created_at)),
            h("span", { class: "group-sub" }, [`${report.days} 天`, `${count(report.messages)} 条消息`, `${report.people} 人`, report.trigger && `${report.trigger}发起`].filter(Boolean).join(" · ")),
          ),
          h("span", { class: "price-text none", title: report.topics.join("、") }, report.topics.join("、") || "没有话题"),
          icon("chevron", 16),
        ),
        on ? body(report, el) : "",
      );
    };
    redraw();
    return el;
  }

  function body(report, el) {
    const { theme: used } = detail.sections.report.config;
    let theme = used;
    const image = h("div", { class: "stat-result", hidden: true });
    const text = h("div", { class: "report-text" }, loading());
    api("stats/report", { ...scope, id: report.id })
      .then((result) => (text.textContent = result.text))
      .catch((error) => (text.textContent = error.message));
    const make = button("生成图片", {
      iconName: "image",
      small: true,
      disabled: offline,
      onclick: () =>
        attempt(make, async () => {
          const { url } = await api("stats/report/image", { ...scope, id: report.id, theme });
          image.replaceChildren(picture(url, "分析报告"));
          image.hidden = false;
        }),
    });
    const send = button("发到群里", {
      iconName: "send",
      small: true,
      disabled: offline,
      onclick: async () => {
        // 主题没换时，按设置发图片或文字
        if (await attempt(send, () => api("stats/report/send", { ...scope, id: report.id, theme: theme === used ? "" : theme }))) toast("已发送");
      },
    });
    const remove = button("删除", {
      iconName: "trash",
      small: true,
      kind: "text-danger",
      onclick: async () => {
        if (!(await confirm("删除这份报告？", "删除后不能恢复。", "删除", true))) return;
        if (!(await attempt(remove, () => api("stats/report/delete", { ...scope, id: report.id })))) return;
        toast("已删除");
        opened.delete(report.id);
        el.remove();
        if (!list.childElementCount) list.replaceChildren(empty("还没有分析报告"));
      },
    });
    return h(
      "div",
      { class: "price-body" },
      report.errors.length > 0 && h("p", { class: "notice" }, `有几部分没有分析成功。${report.errors.join("；")}`),
      h(
        "div",
        { class: "stat-tools" },
        select(
          meta.stats.themes,
          theme,
          (value) => {
            theme = value;
            image.hidden = true;
          },
          { label: "图片主题", small: true, width: 140 },
        ),
        make,
        h("span", { class: "spacer" }),
        send,
        remove,
      ),
      image,
      text,
    );
  }

  load();
  const lengths = Array.from({ length: meta.stats.days_max }, (_, i) => ({ value: i + 1, label: `最近 ${i + 1} 天` }));
  return [
    h(
      "div",
      { class: "stat-tools" },
      h("span", { class: "inline" }, select(lengths, days, (value) => (days = value), { label: "分析最近几天", width: 124 }), analyze),
      h("span", { class: "spacer" }),
      h("span", { class: "inline" }, select([{ value: "", label: "按设置选画风" }, ...meta.stats.styles], style, (value) => (style = value), { label: "画风", width: 150 }), comic),
    ),
    status,
    list,
  ];
}

// ---------- 设置 ----------

function textInput(value, onchange, { label, placeholder, max = 200, width = 220 }) {
  const input = h("input", { class: "input", type: "text", maxlength: max, placeholder, "aria-label": label, oninput: () => onchange(input.value.trim()) });
  input.value = value;
  return h("span", { class: "with-suffix", style: `--w:${width}px` }, input);
}

/** 多选；至少留一项由保存时检查。 */
function picks(options, chosen, onchange) {
  let list = [...chosen];
  return h(
    "div",
    { class: "chips picks" },
    options.map(({ value, label, desc }) => {
      const btn = h(
        "button",
        {
          type: "button",
          title: desc,
          onclick: () => {
            const on = !list.includes(value);
            list = options.map((x) => x.value).filter((x) => (x === value ? on : list.includes(x)));
            sync();
            onchange(list);
          },
        },
        label,
      );
      const sync = () => {
        btn.className = `chip${list.includes(value) ? " active" : ""}`;
        btn.setAttribute("aria-pressed", String(list.includes(value)));
      };
      sync();
      return btn;
    }),
  );
}

function personaSelect(meta, value, onchange, label, none) {
  const { personas, no_persona: off } = meta.stats;
  const options = [{ value: "", label: "跟随会话的人格" }, { value: off, label: none }, ...personas.map((x) => ({ value: x, label: x }))];
  return select(withCurrent(options, value), value, onchange, { label, width: 200 });
}

function keepRows(editor, data, set, redraw, what) {
  const { caps, meta } = editor;
  const needs = { 群相册: "album", 群文件: "files" };
  const options = meta.stats.keeps.filter(({ value }) => !needs[value] || caps.has(needs[value]) || value === data.keep);
  if (options.length < 2) return null;
  const album = data.keep === "群相册";
  return [
    row(
      "另存图片",
      `发出${what}的同时存一份`,
      select(
        options,
        data.keep,
        (value) => {
          data.keep = value;
          redraw();
        },
        { label: "另存图片", width: 140 },
      ),
    ),
    needs[data.keep] &&
      row(album ? "相册名" : "文件夹名", album ? "留空则存到第一个相册" : "留空则存到根目录；没有这个文件夹时会新建", textInput(data.keep_name, set("keep_name"), { label: album ? "相册名" : "文件夹名", max: 60, width: 200 })),
  ];
}

/** 定时推送发言榜的列表。 */
function pushRows(meta, list, onchange) {
  const [daily, weekly, monthly] = meta.stats.repeats;
  const box = h("div", { class: "pushes" });
  const draw = () => {
    box.replaceChildren(
      ...list.map((item, index) => {
        const time = h("input", { type: "text", class: "input time", inputmode: "numeric", maxlength: 5, placeholder: "22:00", "aria-label": "推送时间" });
        time.value = item.time ?? "";
        time.addEventListener("input", () => {
          item.time = parseClock(time.value);
          time.classList.toggle("invalid", !item.time);
          onchange();
        });
        return h(
          "div",
          { class: "push" },
          select(
            meta.stats.repeats.map((x) => ({ value: x, label: x })),
            item.every,
            (value) => {
              Object.assign(item, { every: value, day: 1 });
              draw();
              onchange();
            },
            { label: "推送周期", small: true, width: 84 },
          ),
          item.every === weekly &&
            select(
              WEEKDAYS.map((label, i) => ({ value: i + 1, label })),
              item.day,
              (value) => {
                item.day = value;
                onchange();
              },
              { label: "星期几", small: true, width: 84 },
            ),
          item.every === monthly &&
            number(
              item.day,
              (value) => {
                item.day = value;
                onchange();
              },
              { min: 1, max: 31, label: "几号", suffix: "号", width: 84 },
            ),
          time,
          h("span", { class: "muted" }, "推送"),
          select(
            meta.stats.periods.map((x) => ({ value: x.value, label: `${x.label === "总" ? "总" : x.label}发言榜` })),
            item.range,
            (value) => {
              item.range = value;
              onchange();
            },
            { label: "推送哪个发言榜", small: true, width: 130 },
          ),
          button("", {
            iconName: "trash",
            small: true,
            title: "删除这一条",
            onclick: () => {
              list.splice(index, 1);
              draw();
              onchange();
            },
          }),
        );
      }),
      button("添加一条", {
        iconName: "plus",
        small: true,
        onclick: () => {
          list.push({ time: "22:00", every: daily, day: 1, range: "day" });
          draw();
          onchange();
        },
      }),
    );
  };
  draw();
  return box;
}

export function statsBody(editor, data, set, update, redraw) {
  const { meta } = editor;
  const flip = (key) => (value) => {
    data[key] = value;
    redraw();
  };
  // 重画后没填对的内容已经看不到了，不能还留在草稿里
  data.milestones = data.milestones.filter((x) => x !== null);
  return [
    row("统计发言", "按天记录每个人的发言数；指令和机器人自己的消息不算", toggle(data.enabled, flip("enabled"), "统计发言")),
    data.enabled && [
      row("图片样式", "「昼夜切换」在 18 点到次日 6 点用深色", select(meta.stats.card_themes, data.theme, set("theme"), { label: "图片样式", width: 140 })),
      row("显示人数", "发言榜最多列出多少人；指令里也可以写人数", number(data.limit, set("limit"), { min: 1, max: 100, label: "显示人数", suffix: "人" })),
      row("显示变化", "和上一段时间比较发言数和名次", toggle(data.trend, flip("trend"), "显示变化")),
      data.trend && row("总榜趋势的天数", "总榜没有上一段时间，改为比较最近这些天的前后两半", number(data.trend_days, set("trend_days"), { min: 2, max: 30, label: "总榜趋势的天数", suffix: "天" })),
      row("AI 头衔", "每天第一次出榜时，用大模型给榜上的人起头衔", toggle(data.titles, set("titles"), "AI 头衔")),
      row("定时推送", "到时间后把发言榜发到群里；没有人发言时不发", pushRows(meta, data.pushes, update), { stack: true }),
      row("发言里程碑", "有人的总发言达到下面的数量时，在群里发一张成就卡片", toggle(data.milestone, set("milestone"), "发言里程碑")),
      row(
        "里程碑",
        "「查看发言」会显示达到了哪一个、离下一个还差多少",
        tags(data.milestones.map(String), (list) => set("milestones")(list.map((x) => (/^\d{1,9}$/.test(x) ? Number(x) : null))), { label: "里程碑", placeholder: "输入数字后按回车" }),
        { stack: true },
      ),
      editor.detail.reactions && row("表情回应计入发言", "给消息贴表情也算一条", toggle(data.reactions, set("reactions"), "表情回应计入发言")),
      row("不统计的人", "群里的其他机器人可以填在这里", tags(data.ignore, set("ignore"), { label: "不统计的人", placeholder: "输入账号后按回车，可一次粘贴多个" }), { stack: true }),
    ],
  ];
}

export function reportBody(editor, data, set, update, redraw) {
  const { meta } = editor;
  const flip = (key) => (value) => {
    data[key] = value;
    redraw();
  };
  data.times = data.times.filter(Boolean);
  const [topics, titles, quotes] = meta.stats.modules;
  const caption = h("textarea", { class: "input", rows: 2, maxlength: 500, placeholder: "留空则只发报告", "aria-label": "附带文字", oninput: () => set("caption")(caption.value) });
  caption.value = data.caption;
  const has = (name) => data.modules.includes(name);
  const image = data.output === "图片";
  const saved = editor.detail.history === false ? "这个平台读不到以前的消息，第一次使用后开始在本机保存聊天文字" : "开启定时发送或分批分析后，会在本机保存聊天文字";
  return [
    h("p", { class: "notice" }, `群分析会把聊天文字交给大模型。${saved}，到期自动删除，保留天数在「全局设置」里设置。`),
    row("群分析", "用大模型总结群里最近聊了什么", toggle(data.enabled, flip("enabled"), "群分析")),
    data.enabled && [
      row("定时发送", "每天到时间后自动分析并发到群里", toggle(data.auto, flip("auto"), "定时发送")),
      data.auto &&
        row("发送时间", "可以填多个", tags(data.times, (list) => set("times")(list.map(parseClock)), { label: "发送时间", placeholder: "输入 23:00 后按回车" }), { stack: true }),
      row("分析天数", "每次分析最近几天的聊天", number(data.days, set("days"), { min: 1, max: meta.stats.days_max, label: "分析天数", suffix: "天" })),
      row("最少消息数", "文字消息不到这个数就不分析", number(data.min_messages, set("min_messages"), { min: 1, max: 5000, label: "最少消息数", suffix: "条" })),
      row("最多分析的消息数", "超过时只看最近的这些，越多用的 Token 越多", number(data.max_messages, set("max_messages"), { min: 50, max: 5000, label: "最多分析的消息数", suffix: "条" })),
      row("分批分析", "聊天多的群可以开启：消息攒够一批就先分析，出报告时再合并，不会漏掉较早的内容", toggle(data.incremental, flip("incremental"), "分批分析")),
      data.incremental && row("每批消息数", null, number(data.batch, set("batch"), { min: 50, max: 2000, label: "每批消息数", suffix: "条" })),
      row(
        "报告内容",
        "点击切换；每一项都会调用一次大模型",
        picks(
          meta.stats.modules.map((x) => ({ value: x, label: x })),
          data.modules,
          flip("modules"),
        ),
        { stack: true },
      ),
      has(topics) && row("话题数量", null, number(data.topics, set("topics"), { min: 1, max: 15, label: "话题数量", suffix: "个" })),
      has(titles) && row("称号数量", "发言最多的几个人", number(data.titles, set("titles"), { min: 1, max: 20, label: "称号数量", suffix: "人" })),
      has(titles) && row("性格标签", "称号旁边显示的性格类型", select(meta.stats.labels, data.label, set("label"), { label: "性格标签", width: 140 })),
      has(quotes) && row("金句数量", null, number(data.quotes, set("quotes"), { min: 1, max: 15, label: "金句数量", suffix: "句" })),
      row("分析人格", "用谁的口吻来写", personaSelect(meta, data.persona, set("persona"), "分析人格", "不用人格")),
      row("报告形式", "图片生成失败时会改发文字", select(meta.stats.outputs, data.output, flip("output"), { label: "报告形式", width: 140 })),
      image && row("图片主题", editor.isSingle && "在上面打开一份报告，可以换主题预览", select(meta.stats.themes, data.theme, set("theme"), { label: "图片主题", width: 140 })),
      row("隐藏昵称", "报告里不显示群友的昵称", toggle(data.hide_names, set("hide_names"), "隐藏昵称")),
      row("附带文字", "和报告一起发出", caption, { stack: true }),
      image && keepRows(editor, data, set, redraw, "报告"),
    ],
  ];
}

export function comicBody(editor, data, set, update, redraw) {
  const { meta } = editor;
  const flip = (key) => (value) => {
    data[key] = value;
    redraw();
  };
  return [
    !meta.stats.aigen && h("p", { class: "notice" }, "群漫画需要 AIGen 插件（astrbot_plugin_aigen），现在没有安装或没有启用。"),
    row("定时报告后画漫画", "在上面的「分析设置」里开启定时发送后有效；没有人发指令，费用算在机器人管理员的 AIGen 账户上", toggle(data.auto, set("auto"), "定时报告后画漫画")),
    row("画风", "点击切换；指令里也可以写画风名称", picks(meta.stats.styles, data.styles, flip("styles")), { stack: true }),
    data.styles.length > 1 && row("多种画风时", null, select(meta.stats.orders, data.order, set("order"), { label: "多种画风时", width: 140 })),
    row("AIGen 模型", "填 AIGen 里的模型名称", textInput(data.model, set("model"), { label: "AIGen 模型", placeholder: "留空则用 AIGen 的默认模型" })),
    row("画面比例", "模型不支持时会报错，不确定就选「自动」", select(meta.stats.ratios, data.ratio, set("ratio"), { label: "画面比例", width: 140 })),
    row("清晰度", null, select(meta.stats.resolutions, data.resolution, set("resolution"), { label: "清晰度", width: 140 })),
    row("主角人格", "分镜里的主角按这个人格来写", personaSelect(meta, data.persona, set("persona"), "主角人格", "不用人格")),
    row("主角参考图", "最多用前 4 张；所选模型要支持参考图", editor.images(data, set("images")), { stack: true }),
    keepRows(editor, data, set, redraw, "漫画"),
  ];
}

/** 保存前的检查，不符合时抛出原因。 */
export function checkStats(name, config) {
  if (name === "stats") {
    if (config.milestones.includes(null)) throw new Error("里程碑应为数字");
    if (config.pushes.some((x) => !x.time)) throw new Error("推送时间应为 24 小时制，如 22:00");
  }
  if (name === "report" && config.times.includes(null)) throw new Error("发送时间应为 24 小时制，如 23:00");
}

// ---------- 全局设置里的模型和提示词 ----------

/** 返回「全局设置」里数据统计的各行；set(键) 返回改这一项的函数。 */
export function statsSettings(meta, draft, set) {
  const { prompts, providers } = meta.stats;
  const models = providers.map((x) => ({ value: x.id, label: x.model && x.model !== x.id ? `${x.id}（${x.model}）` : x.id }));

  function prompt({ key, label, builtin, hint }) {
    const name = `stats_prompt_${key}`;
    const area = h("textarea", { class: "input code", rows: 14, maxlength: 20000, spellcheck: "false", "aria-label": `${label}的提示词` });
    area.value = draft[name].trim() ? draft[name] : builtin;
    const tag = h("span", { class: "badge" }, "已修改");
    const undo = button("恢复内置", {
      iconName: "undo",
      small: true,
      onclick: () => {
        area.value = builtin;
        changed();
      },
    });
    const sync = () => {
      tag.hidden = !area.value.trim() || area.value.trim() === builtin.trim();
      undo.disabled = area.value.trim() === builtin.trim();
    };
    const changed = () => {
      sync();
      set(name)(area.value);
    };
    area.addEventListener("input", changed);
    sync();
    return h("details", { class: "prompt" }, h("summary", {}, icon("chevron", 16), h("span", {}, label), tag), h("div", { class: "price-body" }, area, h("div", { class: "stat-tools" }, h("span", { class: "muted" }, `占位符：${hint}`), h("span", { class: "spacer" }), undo)));
  }

  return [
    row(
      "模型",
      "调用失败时会换会话的备用模型再试一次",
      select(withCurrent([{ value: "", label: "跟随会话的模型" }, ...models], draft.stats_provider), draft.stats_provider, set("stats_provider"), { label: "模型", width: 280 }),
    ),
    row("聊天文字保留", "超过后自动删除，不能少于要分析的天数；只有需要分析的群才保存聊天文字", number(draft.stats_keep_days, set("stats_keep_days"), { min: 1, max: 30, label: "聊天文字保留", suffix: "天" })),
    row("提示词", "点击展开修改，清空则用内置的", h("div", { class: "prompts" }, prompts.map(prompt)), { stack: true }),
  ];
}
