import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import { backendReachable, checkBackend, subscribeBackend } from "./api";
import { clearBackendDown, showBackendDown } from "./toast";

// 后端可达性的界面侧（2026-12-11 易用性批次 3）：状态在 api.ts 的请求层维护
// （网络失败记断连、任何 HTTP 响应记恢复），这里只负责订阅与全局看护。

/** 后端是否可达（订阅式）：不可达期间空态组件改渲染错误态。 */
export function useBackendReachable(): boolean {
  return useSyncExternalStore(
    subscribeBackend,
    backendReachable,
    backendReachable,
  );
}

/** 后端恢复（断 → 通）时自动重拉一遍。reload 取最近一次渲染的闭包（恢复可能发生在
 *  任意时刻，不能拿挂载时那份）；reload 自己负责吞错，这里不接返回值。 */
export function useBackendReload(reload: () => void) {
  const reloadRef = useRef(reload);
  useEffect(() => {
    reloadRef.current = reload;
  });
  useEffect(
    () =>
      subscribeBackend((down) => {
        if (!down) reloadRef.current();
      }),
    [],
  );
}

/** 全局后端看护：断连时右下角常驻一条「连不上本地服务」并带「重试」，期间自动探活；
 *  恢复后撤掉提示，各视图经 useBackendReload 自动重拉，壳层经 onRecovered 重拉。
 *  探活只在页面可见时进行（后台页签不空转）。 */
export function BackendWatch({ onRecovered }: { onRecovered: () => void }) {
  const reachable = useBackendReachable();
  const recoveredRef = useRef(onRecovered);
  useEffect(() => {
    recoveredRef.current = onRecovered;
  });
  // 「重试」没成功时把常驻提示重新摆回来（点动作按钮会先撤掉提示）
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (reachable) {
      clearBackendDown();
      return;
    }
    const retry = async () => {
      if (await checkBackend()) recoveredRef.current();
      else setAttempt((value) => value + 1);
    };
    showBackendDown(() => void retry());
    const probe = () => {
      if (document.visibilityState !== "visible") return;
      void checkBackend().then((ok) => {
        if (ok) recoveredRef.current();
      });
    };
    const timer = window.setInterval(probe, 5000);
    document.addEventListener("visibilitychange", probe);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", probe);
    };
  }, [reachable, attempt]);
  return null;
}
