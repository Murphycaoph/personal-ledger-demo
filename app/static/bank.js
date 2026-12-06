/*
 * 银行复核工作台的渐进增强：
 * 1. 点击流水行/上一笔/下一笔时只替换右侧详情与操作栏，URL 同步 raw_id；
 * 2. 表单仍是普通 POST，POST 后的筛选保留由服务端负责；
 * 3. 没有 JS 时所有链接和表单照常整页跳转。
 */
(() => {
  const workspace = document.querySelector("[data-bank-workspace]");
  if (!workspace) return;
  if (typeof window.fetch !== "function" || !window.history.pushState) return;

  const DETAIL = "#bank-detail-panel";
  const ACTION = "#bank-action-panel";

  let pending = null;

  const isModifiedClick = (event) =>
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey;

  const setBusy = (busy) => {
    if (busy) {
      workspace.setAttribute("aria-busy", "true");
    } else {
      workspace.removeAttribute("aria-busy");
    }
  };

  const syncSelectedRow = (rawId) => {
    workspace.querySelectorAll(".flow-row[data-raw-id]").forEach((row) => {
      const selected = Boolean(rawId) && row.dataset.rawId === String(rawId);
      row.classList.toggle("selected", selected);
    });
  };

  const revealDetailIfStacked = () => {
    if (!window.matchMedia("(max-width: 980px)").matches) return;
    const detail = document.querySelector(DETAIL);
    if (!detail) return;
    detail.scrollIntoView({ block: "nearest" });
  };

  const replacePanels = (html) => {
    const parsed = new DOMParser().parseFromString(html, "text/html");
    const nextDetail = parsed.querySelector(DETAIL);
    if (!nextDetail) throw new Error("详情片段缺失");
    const currentDetail = document.querySelector(DETAIL);
    if (!currentDetail) throw new Error("当前详情缺失");
    const importedDetail = document.importNode(nextDetail, true);
    currentDetail.replaceWith(importedDetail);

    const nextAction = parsed.querySelector(ACTION);
    const currentAction = document.querySelector(ACTION);
    if (nextAction && currentAction) {
      currentAction.replaceWith(document.importNode(nextAction, true));
    }
    return importedDetail;
  };

  const focusDetail = () => {
    const detail = document.querySelector(DETAIL);
    if (detail) detail.focus({ preventScroll: true });
  };

  const load = async (url, { push = true, focus = false } = {}) => {
    const target = new URL(url, window.location.href);
    if (pending) pending.abort();
    const controller = new AbortController();
    pending = controller;
    setBusy(true);
    const requestUrl = new URL(target.href);
    requestUrl.searchParams.set("partial", "1");
    try {
      const response = await fetch(requestUrl.href, {
        headers: { "X-Bank-Partial": "1", Accept: "text/html" },
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const html = await response.text();
      const nextDetail = replacePanels(html);
      syncSelectedRow(nextDetail.dataset.bankSelectedRaw || null);
      if (push) {
        window.history.pushState({ bankReview: true }, "", target.href);
      }
      if (focus) focusDetail();
      revealDetailIfStacked();
    } catch (error) {
      if (error && error.name === "AbortError") return;
      // 局部更新失败就退回普通整页跳转，保证仍然可用。
      window.location.assign(target.href);
    } finally {
      if (pending === controller) {
        pending = null;
        setBusy(false);
      }
    }
  };

  const followLink = (link, event) => {
    if (!link || isModifiedClick(event) || link.hasAttribute("download")) return;
    event.preventDefault();
    load(link.href, { push: true, focus: event.detail === 0 });
  };

  document.addEventListener("click", (event) => {
    if (event.defaultPrevented) return;
    const target = event.target instanceof Element ? event.target : null;
    if (!target || !workspace.contains(target)) return;

    const link = target.closest("a[data-bank-detail-link]");
    if (link) {
      followLink(link, event);
      return;
    }

    // 点击行内空白也算选中该行；复选框、按钮和行内已有链接保持各自行为。
    const row = target.closest(".flow-row[data-raw-id]");
    if (!row || target.closest("input, button, a, label")) return;
    const rowLink = row.querySelector("a[data-bank-detail-link]");
    if (rowLink) followLink(rowLink, event);
  });

  window.addEventListener("popstate", () => {
    if (window.location.pathname !== "/banking/review") return;
    load(window.location.href, { push: false });
  });
})();
