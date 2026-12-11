import { Component } from "react";
import type { ErrorInfo, ReactNode } from "react";
import { Icon } from "./Icon";

// 错误边界（2026-11-27 审计 P0）：此前任一视图渲染抛错会卸载整棵树白屏。
// 只兜渲染期异常；事件回调里的异常仍走各处 toast，不被这里吞掉。
// 2026-12-11 易用性批次 3：加 variant="pane" —— 懒加载视图与常驻视图各自包一层，
// 单个视图崩溃（含 chunk 拉取失败，典型是后端重建后旧页面还在请求旧哈希的文件）
// 只塌那一格，侧栏与其它视图照常可用；切走再切回（resetKey 变化）自动重试。
// 「尝试恢复」清掉边界状态重挂子树（视图状态会重置）；数据都在本机，刷新同样安全。
// 注意：React.lazy 对加载失败的 chunk 是永久记败的——这类情况识别出来后只给「刷新页面」。
type BoundaryProps = {
  children: ReactNode;
  variant?: "page" | "pane";
  resetKey?: string;
};
type BoundaryState = { error: Error | null };

// 代码块没加载到时各浏览器的原话（Chrome / Firefox / Safari / Vite 的 CSS 预加载）。
// 只按这几种固定形状认，不猜别的。
const STALE_CHUNK =
  /dynamically imported module|Importing a module script failed|Loading (?:CSS )?chunk|Unable to preload CSS/i;

export class ErrorBoundary extends Component<BoundaryProps, BoundaryState> {
  state: BoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): BoundaryState {
    return { error };
  }

  componentDidUpdate(prevProps: BoundaryProps) {
    // 切换视图即解锁：一个视图的崩溃不该让它一直停在错误页，回来时再试一次。
    if (this.state.error && prevProps.resetKey !== this.props.resetKey)
      this.setState({ error: null });
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("视图渲染崩溃", error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    const pane = this.props.variant === "pane";
    const Frame: "main" | "div" = pane ? "div" : "main";
    const staleChunk = STALE_CHUNK.test(this.state.error.message || "");
    return (
      <Frame
        className={
          pane ? "error-boundary error-boundary-pane" : "error-boundary"
        }
      >
        <div className="paper-panel error-boundary-panel">
          <div className="empty">
            <div className="empty-icon">
              <Icon name="museum" />
            </div>
            <h3>{pane ? "这个工作区没能显示出来" : "界面渲染出错了"}</h3>
            {staleChunk ? (
              // 典型场景：后端更新后重启，已经开着的页面还在按旧清单要文件。
              // 「尝试恢复」对它无效（React.lazy 记着这次失败），所以只给刷新。
              <p>
                页面的程序文件没加载到，多半是应用刚更新过版本、这一页还拿着旧版清单。
                刷新一次页面即可，数据都在本机没有丢失。
              </p>
            ) : (
              <p>
                {this.state.error.message || "未知错误"}
                。数据都在本机没有丢失——先试「尝试恢复」，不行再刷新页面。
              </p>
            )}
            <div className="today-empty-actions">
              {!staleChunk && (
                <button
                  className="button secondary"
                  onClick={() => this.setState({ error: null })}
                >
                  尝试恢复
                </button>
              )}
              <button
                className="button primary"
                onClick={() => location.reload()}
              >
                刷新页面
                <Icon name="source" size={15} />
              </button>
            </div>
          </div>
        </div>
      </Frame>
    );
  }
}
