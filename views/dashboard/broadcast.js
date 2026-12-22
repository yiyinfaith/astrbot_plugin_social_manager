// 群聊管理和私聊管理里的广播：填写内容、选收件人、看进度和以前的记录

import { imageBox } from "./images.js?v=1.0.9";
import { busy, button, confirm, empty, failed, h, icon, loading, row, select, toast, toggle } from "./ui.js?v=1.0.9";

const POLL_SECONDS = 2;
const RECORDS_SHOWN = 5;

const card = (title, desc, ...body) => h("section", { class: "card" }, h("header", { class: "card-head" }, h("div", {}, h("h3", {}, title), h("p", {}, desc))), h("div", { class: "card-body" }, body));
const when = (seconds) => new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false });
const who = (x) => `${x.name || (x.kind === "group" ? "群" : "好友")}（${x.id}）`;

async function attempt(btn, task) {
  await busy(btn, async () => {
    try {
      await task();
    } catch (error) {
      toast(error.message, "error");
    }
  });
}

/** 选收件人：可以搜索，也可以全选搜到的。word 是「群」或「人」。 */
function picker(items, word, chosen, onchange) {
  const list = h("div", { class: "pick-list", role: "group", "aria-label": `要发送的${word}` });
  const tally = h("span", { class: "muted" });
  const search = h("input", { class: "input", type: "search", placeholder: word === "群" ? "搜索群名或群号" : "搜索昵称或账号", "aria-label": `搜索${word}`, oninput: () => draw() });
  const rows = () => {
    const text = search.value.trim().toLowerCase();
    return items.filter((g) => !text || g.name.toLowerCase().includes(text) || g.id.toLowerCase().includes(text));
  };
  const changed = () => {
    tally.textContent = `已选 ${chosen.size} 个`;
    onchange();
  };
  const all = button("全选", {
    small: true,
    onclick: () => {
      const shown = rows();
      const every = shown.every((g) => chosen.has(g.id));
      for (const g of shown) every ? chosen.delete(g.id) : chosen.add(g.id);
      draw();
      changed();
    },
  });
  const draw = () => {
    const shown = rows();
    list.replaceChildren(
      ...(shown.length
        ? shown.map((g) => {
            const box = h("input", { type: "checkbox", onchange: () => (box.checked ? chosen.add(g.id) : chosen.delete(g.id), changed()) });
            box.checked = chosen.has(g.id);
            return h("label", { class: "pick-row" }, box, h("span", { class: "group-name" }, g.name || g.id), h("span", { class: "group-sub" }, g.name && g.id));
          })
        : [h("p", { class: "muted" }, `没有找到${word}`)]),
    );
  };
  draw();
  tally.textContent = `已选 ${chosen.size} 个`;
  return h("div", { class: "picker" }, h("div", { class: "stat-tools" }, search, h("span", { class: "spacer" }), tally, all), list);
}

const KINDS = { group: "群广播", friend: "私聊广播", "friend,group": "群和私聊广播" };

/** @param tools { api, upload, platform, items, chat } items 是能选的群或人；chat 为 true 时是私聊管理里的 */
export function broadcastView({ api, upload, platform, items, chat }) {
  const name = chat ? "私聊广播" : "群广播";
  const word = chat ? "人" : "群";
  const [everyone, picked] = chat ? ["friends", "picked_friends"] : ["groups", "picked_groups"];
  const scope = { platform_id: platform.id };
  const draft = { text: "", images: [], to: everyone, bot: "", skip: true };
  const chosen = new Set();
  const compose = h("div", {}, h("section", { class: "card" }, loading()));
  const records = h("div", {});
  const opened = new Set();
  let info = null;
  let timer = 0;
  let every = false;

  const running = () => info?.records.find((x) => x.running && (info.bots.length < 2 || x.bot_id === draft.bot));

  async function load(first = false) {
    clearTimeout(timer);
    try {
      info = await api("broadcast", scope);
    } catch (error) {
      if (first) compose.replaceChildren(h("section", { class: "card" }, failed(error, () => load(true))));
      else timer = setTimeout(load, POLL_SECONDS * 4000);
      return;
    }
    if (first) {
      draft.bot = info.bots[0] ?? "";
      drawCompose();
    }
    drawRecords();
    sync();
    if (info.records.some((x) => x.running)) timer = setTimeout(() => records.isConnected && load(), POLL_SECONDS * 1000);
  }

  let sync = () => {};

  function drawCompose() {
    const text = h("textarea", { class: "input", rows: 4, maxlength: 5000, placeholder: "要发送的内容，可以只发图片", "aria-label": "内容", oninput: () => ((draft.text = text.value), sync()) });
    text.value = draft.text;
    const extra = h("div", {});
    const people = info.friends ? "所有好友" : "私聊过的人";
    const options = [
      { value: everyone, label: chat ? people : "所有群" },
      { value: picked, label: `指定的${word}` },
      { value: "all", label: `所有群和${info.friends ? "好友" : people}` },
      { value: "last", label: "上一次的收件人" },
    ];
    const drawExtra = () => {
      extra.replaceChildren(
        ...(draft.to === picked
          ? [picker(items.filter((g) => info.bots.length < 2 || !g.bots?.length || g.bots.includes(draft.bot)), word, chosen, () => sync())]
          : draft.to === "last"
            ? []
            : [row("跳过最近发过的会话", "上一次的广播还在最近几条消息里时不再发；条数在「全局设置」里改", toggle(draft.skip, (value) => (draft.skip = value), "跳过最近发过的会话"))]),
      );
    };
    const send = button("开始广播", {
      kind: "primary",
      iconName: "send",
      onclick: async () => {
        const label = draft.to === picked ? `选中的 ${chosen.size} 个${word}` : options.find((x) => x.value === draft.to).label;
        if (!(await confirm("开始广播？", `会发给${label}，关闭了「接收广播」的除外。`, "发送"))) return;
        await attempt(send, async () => {
          const { total } = await api("broadcast/send", { ...scope, bot_id: draft.bot, to: draft.to, ids: [...chosen], text: draft.text, images: draft.images, skip_recent: draft.skip });
          toast(`开始广播，共 ${total} 个会话`);
          draft.text = "";
          draft.images = [];
          drawCompose();
          await load();
        });
        sync();
      },
    });
    sync = () => {
      const ready = draft.text.trim() || draft.images.length;
      send.disabled = !platform.online || !info.bots.length || Boolean(running()) || !ready || (draft.to === picked && !chosen.size);
    };
    drawExtra();
    compose.replaceChildren(
      card(
        name,
        `把一段内容发给多个${chat ? "好友" : "群"}，也可以群和好友一起发；在聊天里引用消息发「广播${chat ? " 私聊" : ""}」或「广播 全部」，能原样转发任何类型的消息`,
        info.bots.length > 1 &&
          row(
            "用哪个机器人发",
            null,
            select(
              info.bots.map((x) => ({ value: x, label: x })),
              draft.bot,
              (value) => {
                draft.bot = value;
                chosen.clear();
                drawExtra();
                sync();
              },
              { label: "用哪个机器人发", width: 180 },
            ),
          ),
        !info.bots.length && h("p", { class: "notice" }, "没有在线的机器人，现在不能广播。"),
        row("内容", null, text, { stack: true }),
        row("图片", "最多 9 张，和文字在同一条消息里", imageBox({ api, upload }, draft, () => sync()), { stack: true }),
        row(
          "发给谁",
          null,
          select(
            options,
            draft.to,
            (value) => {
              draft.to = value;
              drawExtra();
              sync();
            },
            { label: "发给谁", width: 180 },
          ),
        ),
        extra,
        h("div", { class: "stat-tools" }, h("span", { class: "spacer" }), send),
      ),
    );
    sync();
  }

  function drawRecords() {
    const rows = every ? info.records : info.records.slice(0, RECORDS_SHOWN);
    const rest = info.records.length - rows.length;
    const more = button(`显示其余 ${rest} 次`, {
      iconName: "chevron",
      small: true,
      onclick: () => {
        every = true;
        drawRecords();
      },
    });
    records.replaceChildren(
      card("广播记录", "每个机器人保留最近 10 次，包括群广播、私聊广播和用指令发的", h("div", { class: "report-list" }, rows.length ? rows.map(item) : empty("还没有发过广播"), rest > 0 && h("div", { class: "more" }, more))),
    );
  }

  function item(record) {
    const on = opened.has(record.id) || record.running;
    const state = record.running
      ? `正在发送 ${record.done}/${record.total}`
      : [`成功 ${record.sent}`, record.skipped.length && `跳过 ${record.skipped.length}`, record.failed.length && `失败 ${record.failed.length}`, record.recalled && `已撤回 ${record.recalled}`, record.cancelled && "中途取消"].filter(Boolean).join("，");
    return h(
      "div",
      { class: `price-item${on ? " open" : ""}` },
      h(
        "button",
        {
          type: "button",
          class: "price-head report-head",
          "aria-expanded": String(on),
          onclick: () => {
            if (opened.has(record.id)) opened.delete(record.id);
            else opened.add(record.id);
            drawRecords();
          },
        },
        h("span", { class: "group-copy" }, h("span", { class: "group-name" }, when(record.created_at)), h("span", { class: "group-sub" }, [record.append ? "追加广播" : KINDS[record.kinds], info.bots.length > 1 && record.bot_id, state].filter(Boolean).join(" · "))),
        h("span", { class: "price-text none" }, record.text || "图片或其他消息"),
        icon("chevron", 16),
      ),
      on ? details(record) : "",
    );
  }

  function details(record) {
    const cancel = button("取消广播", {
      iconName: "close",
      small: true,
      onclick: () =>
        attempt(cancel, async () => {
          await api("broadcast/cancel", { ...scope, bot_id: record.bot_id });
          toast("正在取消");
        }),
    });
    const recall = button("撤回", {
      iconName: "undo",
      small: true,
      kind: "text-danger",
      disabled: !platform.online || !info.recall || !record.recallable,
      title: record.recallable ? "" : "没有可以撤回的消息",
      onclick: async () => {
        if (!(await confirm("撤回这次广播？", `会撤回已经发出的 ${record.recallable} 条消息；发出太久的可能撤不回。`, "撤回", true))) return;
        await attempt(recall, async () => {
          const { done, failed: lost } = await api("broadcast/recall", { ...scope, id: record.id });
          toast(lost ? `撤回了 ${done} 条，${lost} 条失败` : `已撤回 ${done} 条`, lost ? "error" : "success");
          await load();
        });
      },
    });
    const line = (label, rows) => rows.length > 0 && h("p", { class: "muted" }, `${label}：${rows.map((x) => who(x) + (x.reason ? ` ${x.reason}` : "")).join("；")}`);
    return h("div", { class: "price-body" }, record.text && h("div", { class: "report-text" }, record.text), line("跳过", record.skipped), line("失败", record.failed), h("div", { class: "stat-tools" }, h("span", { class: "spacer" }), record.running ? cancel : recall));
  }

  load(true);
  return [h("div", { class: "cards" }, compose, records)];
}
