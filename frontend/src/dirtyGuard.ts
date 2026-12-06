// 未保存守卫（2026-12-06 批次 3 D10）：编辑器在脏态时注册，App 切视图前检查，
// 浏览器刷新/关闭经 beforeunload 兜底。守卫只拦「会丢内容」的编辑态——
// SSE 生成中不拦（服务端续跑，回来重订阅是既有体验）。

const guards = new Map<string, () => boolean>();

/** 编辑器脏态注册：isDirty 返回当前是否有未保存修改；组件卸载时务必注销。 */
export function registerDirtyGuard(key: string, isDirty: () => boolean): void {
  guards.set(key, isDirty);
}

export function unregisterDirtyGuard(key: string): void {
  guards.delete(key);
}

/** 当前所有脏态编辑器的展示名（按 DIRTY_LABELS 映射，未登记的用 key 本身）。 */
export function dirtyKeys(): string[] {
  return [...guards.entries()]
    .filter(([, isDirty]) => {
      try {
        return isDirty();
      } catch {
        return false;
      }
    })
    .map(([key]) => key);
}

const DIRTY_LABELS: Record<string, string> = {
  resume: "我的简历",
  "model-channel": "模型渠道草稿",
  "system-limits": "Agent 执行限额",
  workshop: "简历工坊版本",
  "interview-real": "真实复盘标注",
};

export function dirtyLabels(): string[] {
  return dirtyKeys().map((key) => DIRTY_LABELS[key] || key);
}

// beforeunload 兜底：脏态下刷新/关标签由浏览器原生确认（应用内切换走 App 的守卫弹窗）。
// 模块被 App 导入即安装，无需显式初始化。
let installed = false;
export function installBeforeUnloadGuard(): void {
  if (installed || typeof window === "undefined") return;
  installed = true;
  window.addEventListener("beforeunload", (event) => {
    if (dirtyKeys().length === 0) return;
    event.preventDefault();
    // Chrome 需要 returnValue 才弹原生确认； moderno 浏览器忽略自定义文案。
    event.returnValue = "";
  });
}
