const scan = document.querySelector("[data-scan-status]");
if (scan) {
  const poll = async () => {
    try {
      const response = await fetch(scan.dataset.scanStatus, { cache: "no-store" });
      if (response.redirected) { window.location.reload(); return; }
      if (!response.ok) throw new Error("读取进度失败");
      const status = await response.json();
      if (!["queued", "running"].includes(status.status)) {
        window.location.reload();
        return;
      }
      scan.querySelector("[data-scan-label]").textContent = status.label;
      scan.querySelector("[data-scan-count]").textContent = status.photos_seen;
      scan.querySelector("[data-scan-hashed]").textContent = status.hashed_files;
      scan.querySelector("[data-scan-path]").textContent = status.current_path || "—";
    } catch {
      // 暂时断线时在下一轮重试。
    }
    window.setTimeout(poll, 2500);
  };
  window.setTimeout(poll, 1500);
}

const review = document.querySelector("[data-review]");
const operation = document.querySelector("[data-operation-status]");
if (operation) {
  const poll = async () => {
    try {
      const response = await fetch(operation.dataset.operationStatus, { cache: "no-store" });
      if (!response.ok || response.redirected) return;
      const status = await response.json();
      if (!["queued", "running"].includes(status.status)) {
        window.location.reload();
        return;
      }
      operation.querySelector("[data-operation-done]").textContent = status.done;
    } catch {
      // 网络恢复后继续刷新批次状态。
    }
    window.setTimeout(poll, 2000);
  };
  window.setTimeout(poll, 1100);
}

if (review) {
  const choices = [...review.querySelectorAll('input[name="remove"]')];
  const output = review.querySelector("[data-review-count]");
  const submit = review.querySelector('button[type="submit"]');
  const allowWholeGroup = review.hasAttribute("data-allow-whole-group");
  const isolateAll = review.querySelector("[data-isolate-all]");
  const updateChoices = () => {
    const selected = choices.filter((choice) => choice.checked).length;
    for (const choice of choices) {
      choice.closest("[data-photo-card]").classList.toggle("selected", choice.checked);
    }
    const allSelected = selected === choices.length;
    output.textContent = allSelected && !allowWholeGroup
      ? "请至少保留一份"
      : `保留 ${choices.length - selected} 份 · 拟隔离 ${selected} 份${allSelected ? "（整组）" : ""}`;
    submit.disabled = allSelected && !allowWholeGroup;
  };
  if (isolateAll) {
    isolateAll.hidden = false;
    isolateAll.addEventListener("click", () => {
      for (const choice of choices) choice.checked = true;
      updateChoices();
    });
  }
  review.addEventListener("change", updateChoices);
  for (const button of review.querySelectorAll("[data-keep]")) {
    button.addEventListener("click", () => {
      for (const choice of choices) choice.checked = choice.value !== button.dataset.keep;
      updateChoices();
    });
  }
  updateChoices();
}

const dialog = document.getElementById("photo-dialog");
const dialogImage = document.getElementById("dialog-image");
const caption = document.getElementById("dialog-caption");
for (const button of document.querySelectorAll("[data-preview]")) {
  button.addEventListener("click", () => {
    caption.textContent = button.dataset.caption;
    dialogImage.alt = button.dataset.caption;
    dialogImage.src = button.dataset.preview;
    dialog.showModal();
  });
}
dialog.addEventListener("close", () => dialogImage.removeAttribute("src"));
dialogImage.addEventListener("error", () => {
  caption.textContent = `${dialogImage.alt} · 预览暂不可用`;
});

for (const image of document.querySelectorAll(".photo-frame img")) {
  const showFallback = () => image.parentElement.classList.add("unavailable");
  image.addEventListener("error", showFallback);
  if (image.complete && !image.naturalWidth) showFallback();
}
