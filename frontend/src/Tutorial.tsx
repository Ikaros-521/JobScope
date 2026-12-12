import { useCallback, useEffect, useLayoutEffect, useState } from "react";
import type { CSSProperties, KeyboardEvent } from "react";

// 使用教程（遮罩指引）：首次打开工作区自动弹出，每步高亮对应界面元素，可随时跳过；
// 看完或跳过后按版本记忆不再自动出现，侧栏底部「使用教程」可随时重看。
//
// 【维护约定】后续功能更新影响了教程里描述的流程、入口名称或指向的界面元素时，
// 必须同步修改下方 STEPS，并递增 TUTORIAL_VERSION：版本号变化会让看过旧版教程
// 的用户重新看到一次，避免教程与实际界面脱节。
export const TUTORIAL_VERSION = 24;
const TUTORIAL_STORAGE_KEY = "jobscope-tutorial-done";

// App 用它判断是否需要自动弹出；已看版本低于当前版本即视为「首次/改版后第一次」。
export function tutorialSeenVersion(): number {
  try {
    return Number(localStorage.getItem(TUTORIAL_STORAGE_KEY)) || 0;
  } catch {
    return 0;
  }
}
function markTutorialSeen() {
  try {
    localStorage.setItem(TUTORIAL_STORAGE_KEY, String(TUTORIAL_VERSION));
  } catch {
    /* 存储不可用时仅本次会话生效 */
  }
}

type TutorialStep = {
  selector?: string; // 要高亮的元素；缺省或找不到（含不在视口内）时显示居中卡片
  placement?: "auto" | "right"; // right：卡片放目标右侧（适合窄高的侧栏目标）
  title: string;
  body?: string;
  list?: string[];
};

// 步骤只指向稳定存在的元素（空档案的新用户也能看到）：侧栏的常用入口与「全部工作区」
// （2026-12-12 批次 7 导航分层；教程打开时 App 会强制展开「全部工作区」，看完恢复用户自己的
// 展开状态）。选择器里的导航 id 要与 navigation.ts 的分段 id 对得上，守卫在
// tests/test_frontend_navigation.py。
// 按实际使用流程排序：导入岗位 → 各功能区 → 评估适配闭环。
const STEPS: TutorialStep[] = [
  {
    title: "欢迎使用知根 JobScope",
    body: "这是一个本地岗位研究工作台：把岗位要求、公司证据和你的经历逐项核对，辅助投递决策。核心流程三步：导入岗位 → 保存简历与偏好 → 评估适配。接下来用 8 步带你过一遍，可随时跳过。",
  },
  {
    selector: ".job-entry-actions",
    title: "第一步：把岗位收进档案",
    body: "岗位研究的起点，三种导入方式：",
    list: [
      "从 Boss 导入：捕获你在项目浏览器里看到的页面，粘贴分享链接，或一键导入收藏 / 同步投递记录",
      "粘贴已有岗位 JD：把手头现成的职位描述存为档案",
      "查找外部岗位：从外部数据源检索并采集。所有档案保留原文与出处",
    ],
  },
  {
    selector: "#nav-quick",
    placement: "right",
    title: "常用入口：日常只看这五个",
    list: [
      "全局对话：AI 求职 Agent 的主入口——能采集岗位、查公司工商信息、检索档案与知识库、复盘投递漏斗、收藏与匹配岗位、生成评估/优化/面试跳转卡；今日概览顶部也有快捷入口",
      "今日概览：每天的第一屏——Agent 快捷入口、投递待办（可就地推进状态 / 记跟进 / 生成话术）、近 7 天新岗位与备份提醒",
      "岗位研究：筛选、批量编辑、星标收藏，卡片点开即详情；卡片直接显示适配分 / 公司可靠度 / 完整JD / 管线状态，可按适配分排序",
      "收藏：投递管线跟进（意向 / 已投递 / 面试中…），可反查刷新过期数据，「同步 Boss 投递」按 Boss 投递记录一键回填已投递；标星即自动评估（可在设置中心关闭）",
      "公司资料库：输入公司名（库里没有的新公司也可以）→ 展开「多平台检索」勾选渠道与信号来源，一个按钮采集，采完自动重算求职参考；每条资料标明信息源，可按公司与来源类型筛选；公司对话与背景资料在此沉淀",
    ],
  },
  {
    selector: "#nav-group-all",
    placement: "right",
    title: "全部工作区：其余功能都收在这里",
    body: "默认收起，点一下展开，展开后会记住。常用入口之外的 13 个视图按用途分四段：",
    list: [
      "找机会：公司对比——把多份岗位放进同一张表横评对比",
      "备战面试、我的材料、系统：见接下来三步",
    ],
  },
  {
    selector: "#nav-section-prep",
    placement: "right",
    title: "备战面试",
    list: [
      "模拟面试：AI 面试官按岗位画像逐题追问（评估缺口=追问重点），支持消息气泡 TTS 朗读、开启「语音模式」自动播报新提问以及麦克风语音回答（复用本地 ASR）；出题完成后的题单页可「一键生成全部参考答案」考前备课，面试中遇到不会的题也能对当前题现场生成「参考答案」当堂学（只给自己看，面试官看不到，复盘留档），结束后给逐题复盘与好差答案对比；页内还有「真实复盘」——把外部 ASR 转写的真面试逐字稿粘进来（自带「候选人/面试官」前缀的标准格式直接导入，免模型标注），核对说话人后生成结合 JD 的复盘报告；复盘里答得不好的题可一键「错题强化」——「错题强化官」给每道错题换问法重考一遍，盯住上次缺失的要素追问，新复盘逐题对照上次；以及「面经」——搜抖音真实面经视频，勾选后自动下载、转写并整理成结构化面经（语音识别是可选组件，不装也能按标题简介出简介版），已整理的面经会反哺模拟面试出题",
      "备战计划：填备战重点、目标岗位和每日时长，模型读取本机面试复盘/失败归因/JD 后生成教练诊断与具体练法（未配置模型自动退规则版），排成每天一场模拟面试 + 一项专项练习，复盘完成自动打卡；今天要做的事也会出现在今日概览；一轮结束后可一键开新一轮",
      "反向JD测评：页内两种考卷——「JD 取舍卷」每题 4 段真实 JD 片段，点出最想投和最不想投的各一条，反推你的隐性筛选条件（报告给的是各片段被选为最想投/最不想投的比例和优先/回避筛选关键词，可一键写入求职偏好）；「工作风格卷」用 49 句陈述按同意程度作答，出四轴工作风格剖面、各极的优势和找工作时该找/该慎的 JD 信号；两卷都做完会互相印证",
      "失败博物馆：面试复盘页底部的可控/不可控归因标注，跨场次重复失分点在这里自动点名并给下一场准备建议；不可控因素只定位不评判",
    ],
  },
  {
    selector: "#nav-section-materials",
    placement: "right",
    title: "我的材料",
    list: [
      "我的简历：保存投递版简历，是评估适配的依据",
      "简历工坊：从资料库取材，针对岗位产出优化简历",
      "个人资料库：存完整版材料（项目 / 工作 / 技能 / 证书 / 空窗经历…）；其中「求职偏好」类可提前申报硬性条件——到岗方式、排班作息、薪资期望、学历门槛等，启用后评估适配会自动作为已确认事实判上；「空窗经历」类供空窗期叙事生成与面试专题取材",
      "生存跑道：月支出 / 存款 / 社保 / 失业金的私人参考面板——只存本机、不进模型分析，金额不出本页；Offer 对比旁有跳转入口",
      "知识库：沉淀你自己的参考材料，所有对话范围可用",
    ],
  },
  {
    selector: "#nav-section-system",
    placement: "right",
    title: "系统",
    list: [
      "数据与采集：外部岗位检索；Boss 等需登录平台先在这里打开专用浏览器登录，再用浏览器入口采集",
      "设置中心：首次使用先在「模型设置」配置分析模型；「标星即评估」等自动化开关也在这里",
      "运行日志：排查采集与分析问题的第一现场",
    ],
  },
  {
    title: "第二步：评估适配",
    body: "选中一份岗位档案，点「评估适配」：系统按 JD 逐项对照你的简历与偏好，给出满足 / 部分满足 / 未满足 / 待确认。「待确认」项可在判断列手动改判，按你的确认重算并跨重评沿用。岗位详情里还有求职参考（公司背景评分）与一键完备（自动收集公司资料）。",
  },
  {
    title: "准备好了",
    body: "分数仅供辅助比较，不代表录用概率；所有资料保留原始出处，未知就留作未知。「全部工作区」随时可展开收起，本教程可在侧栏底部「使用教程」重看。",
  },
];

const CARD_WIDTH = 380;

// 按目标位置摆卡片：优先目标下方，空间不足放上方，水平夹在视口内；placement=right 放右侧。
function cardPosition(
  rect: DOMRect,
  placement: "auto" | "right",
): CSSProperties {
  const width = Math.min(CARD_WIDTH, window.innerWidth - 32);
  const estimatedHeight = 250;
  const clampTop = (top: number) =>
    Math.min(
      Math.max(16, top),
      Math.max(16, window.innerHeight - estimatedHeight - 16),
    );
  if (placement === "right" && rect.right + width + 42 <= window.innerWidth) {
    return {
      top: clampTop(rect.top + rect.height / 2 - estimatedHeight / 2),
      left: rect.right + 14,
      width,
    };
  }
  const left = Math.min(
    Math.max(16, rect.left + rect.width / 2 - width / 2),
    window.innerWidth - width - 16,
  );
  if (
    rect.bottom + estimatedHeight + 24 <= window.innerHeight ||
    rect.bottom <= window.innerHeight / 2
  ) {
    return { top: clampTop(rect.bottom + 14), left, width };
  }
  return { top: clampTop(rect.top - estimatedHeight - 14), left, width };
}

export default function Tutorial({
  open,
  onClose,
}: {
  open: boolean;
  onClose: () => void;
}) {
  const [index, setIndex] = useState(0);
  const [rect, setRect] = useState<DOMRect | null>(null);
  const step = STEPS[index];
  const last = index === STEPS.length - 1;

  // 打开即记版本：看过就是看过，中途刷新/关闭也不再自动弹出（重看走侧栏入口）。
  useEffect(() => {
    if (!open) return;
    setIndex(0);
    markTutorialSeen();
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = previousOverflow;
    };
  }, [open]);

  // Escape 跳过教程；capture 阶段拦截，避免按键漏给底层弹窗逻辑。
  useEffect(() => {
    if (!open) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open, onClose]);

  const measure = useCallback(() => {
    const target = step.selector
      ? document.querySelector<HTMLElement>(step.selector)
      : null;
    if (!target) {
      setRect(null);
      return;
    }
    const box = target.getBoundingClientRect();
    // 元素不在当前视口（被折叠、移动端隐藏的侧栏等）时回退为居中卡片，不给屏幕外目标画框。
    const visible =
      box.width > 0 &&
      box.height > 0 &&
      box.bottom > 0 &&
      box.top < window.innerHeight &&
      box.right > 0 &&
      box.left < window.innerWidth;
    setRect(visible ? box : null);
  }, [step.selector]);

  // 换步、窗口尺寸变化、页面/内部面板滚动时，高亮框跟随目标重算。
  useLayoutEffect(() => {
    if (!open) return;
    const target = step.selector
      ? document.querySelector<HTMLElement>(step.selector)
      : null;
    target?.scrollIntoView({ block: "nearest" });
    measure();
  }, [open, index, measure]);
  useEffect(() => {
    if (!open) return;
    window.addEventListener("resize", measure);
    window.addEventListener("scroll", measure, true);
    return () => {
      window.removeEventListener("resize", measure);
      window.removeEventListener("scroll", measure, true);
    };
  }, [open, measure]);

  if (!open) return null;
  const style = rect ? cardPosition(rect, step.placement ?? "auto") : null;
  const stop = (event: KeyboardEvent) => {
    if (event.key === "Escape") {
      event.stopPropagation();
      onClose();
    }
  };
  return (
    <div
      className="tutorial-overlay"
      role="dialog"
      aria-modal="true"
      aria-label="使用教程"
      onKeyDown={stop}
    >
      {!rect && <div className="tutorial-dim" />}
      {rect && (
        <div
          className="tutorial-highlight"
          style={{
            top: rect.top - 6,
            left: rect.left - 6,
            width: rect.width + 12,
            height: rect.height + 12,
          }}
        />
      )}
      <section
        className={`tutorial-card${rect ? "" : " centered"}`}
        style={style ?? undefined}
      >
        <h2>{step.title}</h2>
        {step.body && <p>{step.body}</p>}
        {step.list && (
          <ul>
            {step.list.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        )}
        <div className="tutorial-footer">
          <span className="tutorial-progress">
            {index + 1} / {STEPS.length}
          </span>
          <div className="tutorial-actions">
            {!last && (
              <button className="text-button" onClick={onClose}>
                跳过教程
              </button>
            )}
            {index > 0 && (
              <button
                className="button secondary small"
                onClick={() => setIndex((value) => value - 1)}
              >
                上一步
              </button>
            )}
            <button
              className="button primary small"
              autoFocus
              onClick={() => {
                if (last) onClose();
                else setIndex((value) => value + 1);
              }}
            >
              {last ? "开始使用" : "下一步"}
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}
