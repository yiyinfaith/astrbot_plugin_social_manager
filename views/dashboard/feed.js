// bot管理里的说说：发表、查看好友和自己的说说、点赞、评论和回复

import { imageBox } from "./images.js?v=1.0.10-3";
import { busy, button, confirm, dialog, empty, failed, h, icon, loading, number, row, select, tags, toast, toggle } from "./ui.js?v=1.0.10-3";

const TEXT_MAX = 5000;
const when = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false, dateStyle: "short", timeStyle: "short" }) : "");
const face = (url) => h("span", { class: "avatar" }, url ? h("img", { src: url, alt: "", referrerpolicy: "no-referrer", loading: "lazy" }) : icon("contacts", 18));

async function attempt(btn, task) {
  await busy(btn, async () => {
    try {
      await task();
    } catch (error) {
      toast(error.message, "error");
    }
  });
}

const scopeOf = ({ detail }) => ({ platform_id: detail.platform_id, bot_id: detail.bot_id });
const isOffline = ({ platform, detail }) => !platform.online || !detail.online;

/** 「发说说」。写到一半切换标签页时，内容留在 editor.post 里。 */
export function publishCard(editor) {
  const { api } = editor;
  const scope = scopeOf(editor);
  const offline = isOffline(editor);
  const draft = (editor.post ??= { text: "", images: [] });
  const text = h("textarea", { class: "input", rows: 4, maxlength: TEXT_MAX, placeholder: "说说的内容，可以只发图片", "aria-label": "说说的内容", oninput: () => ((draft.text = text.value), sync()) });
  text.value = draft.text;
  const pictures = h("div", {});
  const drawPictures = () => pictures.replaceChildren(imageBox({ api, upload: editor.uploadFile }, draft, () => sync()));
  const write = button("根据群聊写一条", {
    disabled: offline,
    title: "挑一个最近有人聊天的群，用大模型写一条放到输入框里，不会直接发表",
    onclick: async () => {
      if (draft.text.trim() && !(await confirm("替换现在的内容？", "写好后会替换输入框里的文字。", "替换"))) return;
      await attempt(write, async () => {
        const result = await api("feed/write", scope);
        draft.text = text.value = result.text;
      });
      sync();
    },
  });
  const send = button("发表", {
    kind: "primary",
    iconName: "send",
    onclick: async () => {
      if (!(await confirm("发表这条说说？", "会发到机器人自己的 QQ 空间，好友都能看到。", "发表"))) return;
      await attempt(send, async () => {
        await api("feed/publish", { ...scope, text: draft.text, images: draft.images });
        toast("已发表");
        draft.text = text.value = "";
        draft.images = [];
        drawPictures();
      });
      sync();
    },
  });
  const sync = () => (send.disabled = offline || !(draft.text.trim() || draft.images.length));
  drawPictures();
  sync();
  return [
    offline && h("p", { class: "notice" }, "这个账号没有连接，现在不能使用说说。"),
    row("内容", null, text, { stack: true }),
    row("图片", "最多 9 张", pictures, { stack: true }),
    h("div", { class: "stat-tools" }, h("span", { class: "spacer" }), write, send),
  ];
}

/** 「说说」：好友动态、机器人自己的，或者某一个人的。 */
export function feedCard(editor) {
  const { api } = editor;
  const scope = scopeOf(editor);
  if (isOffline(editor)) return empty("这个账号没有连接");
  const list = h("div", { class: "feed-list" }, loading());
  const view = { who: "friends", person: "", posts: [], more: false };
  let turn = 0;

  const who = () => (view.who === "person" ? view.person : view.who);

  async function load(start = 0) {
    const mine = ++turn;
    if (!start) list.replaceChildren(loading());
    try {
      const result = await api("feed", { ...scope, who: who(), start });
      if (mine !== turn) return;
      // 翻页期间有人发了新的，会和上一页重复
      const known = new Set(start ? view.posts.map((x) => x.tid) : []);
      view.posts = [...(start ? view.posts : []), ...result.posts.filter((x) => !known.has(x.tid))];
      view.next = start + result.posts.length;
      view.more = result.more;
      draw();
    } catch (error) {
      if (mine !== turn) return;
      if (start) toast(error.message, "error");
      else list.replaceChildren(failed(error, () => load()));
    }
  }

  function draw() {
    const more = button("更早的", { iconName: "chevron", small: true, onclick: () => busy(more, () => load(view.next)) });
    list.replaceChildren(...(view.posts.length ? view.posts.map(postItem) : [empty("没有看到说说，可能是没有发过，或者没有对机器人开放")]), view.more ? h("div", { class: "more" }, more) : "");
  }

  function postItem(first) {
    let post = first;
    let open = false;
    const ref = { ...scope, user_id: first.user_id, tid: first.tid };
    const el = h("article", { class: "feed-item" });
    const talk = h("div", { hidden: true });

    const refresh = async () => {
      post = (await api("feed/detail", ref)).post;
      drawTalk();
    };
    const drawTalk = () => {
      const fresh = post.comments.map((x) => commentItem(x));
      talk.replaceChildren(h("div", { class: "feed-comments" }, ...(fresh.length ? fresh : [h("p", { class: "muted" }, "还没有评论")])), replyBox(null));
      count.textContent = post.comments.length ? `评论 ${post.comments.length}` : "评论";
    };

    /** 写评论或回复；target 是要回复的评论。 */
    function replyBox(target, done) {
      const name = target ? `回复 ${target.name}` : "写评论";
      const input = h("textarea", { class: "input", rows: 2, maxlength: TEXT_MAX, placeholder: name, "aria-label": name, oninput: () => (send.disabled = !input.value.trim()) });
      const comment = target && { id: target.id, user_id: target.user_id, time: target.time || "" };
      const write = button("自动生成", {
        small: true,
        title: "用大模型写一句放到输入框里，不会直接发出",
        onclick: () =>
          attempt(write, async () => {
            input.value = (await api("feed/write", { ...ref, comment })).text;
            send.disabled = false;
          }),
      });
      const send = button(target ? "回复" : "评论", {
        small: true,
        kind: "tonal",
        disabled: true,
        onclick: async () => {
          await attempt(send, async () => {
            await api("feed/comment", { ...ref, comment, text: input.value });
            toast(target ? "已回复" : "已评论");
            input.value = "";
            done?.();
            await refresh();
          });
          send.disabled = !input.value.trim();
        },
      });
      return h("div", { class: "feed-reply" }, input, h("div", { class: "stat-tools" }, h("span", { class: "spacer" }), write, send));
    }

    function commentItem(item) {
      const box = h("div", {});
      const toggleReply = () => box.replaceChildren(...(box.childElementCount ? [] : [replyBox(item, () => box.replaceChildren())]));
      return h(
        "div",
        { class: `feed-comment${item.sub ? " sub" : ""}` },
        h("p", {}, h("b", {}, item.name), "：", item.text, h("span", { class: "muted" }, ` ${when(item.time)} `), h("button", { type: "button", class: "text-link", onclick: toggleReply }, "回复")),
        box,
      );
    }

    const count = h("span", {}, post.comments.length ? `评论 ${post.comments.length}` : "评论");
    const toggleTalk = button("", {
      small: true,
      onclick: async () => {
        if (open) {
          open = false;
        } else {
          await attempt(toggleTalk, async () => {
            await refresh();
            open = true;
          });
        }
        talk.hidden = !open;
        toggleTalk.setAttribute("aria-expanded", String(open));
      },
    });
    toggleTalk.append(count);
    toggleTalk.setAttribute("aria-expanded", "false");
    const like = button("点赞", {
      small: true,
      onclick: () =>
        attempt(like, async () => {
          await api("feed/like", ref);
          toast("已点赞");
        }),
    });
    const remove = button("删除", {
      small: true,
      kind: "text-danger",
      onclick: async () => {
        if (!(await confirm("删除这条说说？", "会从机器人的 QQ 空间里删掉，不能恢复。", "删除", true))) return;
        await attempt(remove, async () => {
          await api("feed/delete", ref);
          toast("已删除");
          view.posts = view.posts.filter((x) => x.tid !== post.tid);
          view.next = Math.max(0, view.next - 1);
          draw();
        });
      },
    });
    el.append(
      h("div", { class: "feed-head" }, face(post.avatar), h("span", { class: "group-copy" }, h("span", { class: "group-name" }, post.name), h("span", { class: "group-sub" }, when(post.time)))),
      ...[
        post.text && h("p", { class: "feed-text" }, post.text),
        post.forward && h("p", { class: "feed-forward" }, `转发：${post.forward}`),
        post.images.length > 0 && h("div", { class: "images" }, post.images.map(picture)),
        post.videos.length > 0 && h("p", { class: "muted" }, "含视频，请在 QQ 空间里查看"),
      ].filter(Boolean),
      h("div", { class: "stat-tools" }, like, toggleTalk, h("span", { class: "spacer" }), post.own ? remove : ""),
      talk,
    );
    return el;
  }

  const person = h("input", { class: "input", type: "text", inputmode: "numeric", maxlength: 12, placeholder: "QQ 号，按回车查看", "aria-label": "QQ 号" });
  person.hidden = true;
  const search = () => {
    const uid = person.value.trim();
    if (!/^\d{5,12}$/.test(uid)) return toast("请填写正确的 QQ 号", "error");
    view.person = uid;
    return load();
  };
  person.addEventListener("keydown", (event) => event.key === "Enter" && search());
  const pick = select(
    [
      { value: "friends", label: "好友动态" },
      { value: "self", label: "机器人自己的" },
      { value: "person", label: "某一个人的" },
    ],
    view.who,
    (value) => {
      view.who = value;
      person.hidden = value !== "person";
      if (value !== "person") return load();
      turn += 1;
      view.posts = [];
      list.replaceChildren(empty("填写 QQ 号后查看"));
      person.focus();
      return undefined;
    },
    { label: "看谁的说说", width: 150 },
  );
  const refresh = button("刷新", { iconName: "refresh", small: true, onclick: () => (view.who === "person" ? search() : load()) });
  const guests = button("访客", { small: true, onclick: () => attempt(guests, () => showVisitors(api, scope)) });
  load();
  return [h("div", { class: "stat-tools" }, pick, person, h("span", { class: "spacer" }), guests, refresh), list];
}

function picture(url) {
  const img = () => h("img", { src: url, alt: "说说的图片", referrerpolicy: "no-referrer", loading: "lazy" });
  const view = h("button", { type: "button", class: "image-view", title: "查看大图", onclick: () => dialog({ title: "图片", width: 640, body: h("img", { class: "image-large", src: url, alt: "说说的图片", referrerpolicy: "no-referrer" }), actions: [{ label: "关闭", value: null }] }) }, img());
  view.firstChild.addEventListener("error", () => {
    view.disabled = true;
    view.replaceChildren(h("span", { class: "muted" }, "加载失败"));
  });
  return h("div", { class: "image" }, view);
}

async function showVisitors(api, scope) {
  const { today, total, visitors } = await api("feed/visitors", scope);
  dialog({
    title: "空间访客",
    width: 520,
    body: [
      h("p", { class: "muted" }, `今日 ${today} 人，最近 30 天 ${total} 人`),
      h("div", { class: "feed-visitors" }, visitors.length ? visitors.map((x) => h("div", { class: "feed-head" }, face(x.avatar), h("span", { class: "group-copy" }, h("span", { class: "group-name" }, x.name), h("span", { class: "group-sub" }, [when(x.time), x.source, x.note].filter(Boolean).join(" · "))))) : empty("最近没有访客")),
    ],
    actions: [{ label: "关闭", value: null }],
  });
}

const CRON_HELP = "Cron 表达式，每行一个，依次是分、时、日、月、星期（0 和 7 都是周日）。例如 30 23 * * * 是每天 23:30，0 9 * * 1-5 是周一到周五 9:00，0 */6 * * * 是每 6 小时";

/** 填写 Cron 表达式，下面显示接下来的时间或写错的地方。 */
function cronRow(label, values, onchange, api) {
  const next = h("p", { class: "cron-next", role: "status" });
  let timer = 0;
  let asked = 0;
  const lines = () => box.value.split("\n").map((x) => x.trim()).filter(Boolean);
  const preview = async () => {
    const mine = ++asked;
    const times = lines();
    let text = "";
    let wrong = false;
    try {
      const result = times.length ? await api("feed/times", { times }) : { error: "请至少填写一个时间", next: [] };
      wrong = Boolean(result.error);
      text = result.error || `接下来：${result.next.join("、")}`;
    } catch {
      // 预览失败不影响填写，保存时还会检查
    }
    if (mine !== asked) return;
    next.textContent = text;
    next.classList.toggle("wrong", wrong);
  };
  const box = h("textarea", {
    class: "input cron",
    rows: 2,
    spellcheck: "false",
    placeholder: "30 23 * * *",
    "aria-label": label,
    oninput: () => {
      onchange(lines());
      clearTimeout(timer);
      timer = setTimeout(preview, 400);
    },
  });
  box.value = values.join("\n");
  preview();
  return row(label, CRON_HELP, h("div", {}, box, next), { stack: true });
}

/** 「自动发说说和评论」。 */
export function qzoneBody(data, set, redraw, api) {
  const again = (key) => (value) => {
    set(key)(value);
    redraw();
  };
  const times = (key, label) => cronRow(label, data[key], set(key), api);
  return [
    row("看说说的条数", "「看说说」不写序号时列出几条", number(data.count, set("count"), { min: 1, max: 20, label: "看说说的条数", suffix: "条" })),
    row("评论时点赞", null, toggle(data.like, set("like"), "评论时点赞")),
    row("定时发说说", "到时间后随机挑一个最近有人聊天的群，根据聊天内容写一条发表", toggle(data.post_auto, again("post_auto"), "定时发说说")),
    data.post_auto && times("post_times", "发说说的时间"),
    row("取材范围", "写说说时读取的聊天记录，「发说说」指令也用这里的设置", h("span", { class: "feed-range" }, number(data.post_days, set("post_days"), { min: 1, max: 7, label: "聊天记录的天数", suffix: "天" }), number(data.post_messages, set("post_messages"), { min: 50, max: 2000, step: 50, label: "聊天记录的条数", suffix: "条" }))),
    row("不取材的群", "不读取这些群的聊天记录", tags(data.ignore_groups, set("ignore_groups"), { label: "不取材的群", placeholder: "输入群号后按回车" }), { stack: true }),
    row("定时评论好友的说说", "到时间后评论好友动态里还没有评论过的说说", toggle(data.comment_auto, again("comment_auto"), "定时评论好友的说说")),
    data.comment_auto && times("comment_times", "评论的时间"),
    data.comment_auto && row("每次最多查看", null, number(data.comment_max, set("comment_max"), { min: 1, max: 50, label: "每次最多查看", suffix: "条" })),
    row("随机评论", "有人在群里说话时，按这个概率去评论他最新的一条说说；0 为关闭", number(data.chance, set("chance"), { max: 100, step: 0.1, label: "随机评论的概率", suffix: "%" })),
    row("随机评论后通知", null, select(["当前群", "审批员", "不通知"].map((x) => ({ value: x, label: x })), data.chance_notify, set("chance_notify"), { label: "随机评论后通知", width: 130 })),
    row("不自动评论的人", "定时和随机评论都会跳过这些人", tags(data.ignore_users, set("ignore_users"), { label: "不自动评论的人", placeholder: "输入 QQ 号后按回车" }), { stack: true }),
    row("发送定时任务的结果", "把定时发表和评论的内容发给审批员，审批员在「默认配置 → 机器人账号」里设置", toggle(data.notify, set("notify"), "发送定时任务的结果")),
  ];
}
