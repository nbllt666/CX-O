/**
 * Live2D 动作触发：情绪动作组随机播放 / 说话点头 / 视线聚焦。
 * 行为口径对齐 CX-O-Frontend components/business/live2d/live2d-motion.ts。
 *
 * 动作组依赖模型 model3.json 的 Motions 定义；组不存在时静默跳过。
 */
import type { Live2DModel } from 'pixi-live2d-display';
import type { EmotionType } from '../types';

export interface MotionConfig {
  emotionMotionProbability: number;
  speechMotionProbability: number;
  nodProbability: number;
  waveProbability: number;
  focusSpeed: number;
}

const DEFAULT_CONFIG: MotionConfig = {
  emotionMotionProbability: 0.7,
  speechMotionProbability: 0.5,
  nodProbability: 0.3,
  waveProbability: 0.1,
  focusSpeed: 3.0,
};

/**
 * 动作标签 → Live2D motion group 候选（按序尝试，命中第一个模型存在的组）。
 * 组名比对忽略大小写与 `-`/`_`/空格差异（TapBody ≡ tap_body）。
 * 标签名本身也会作为候选参与匹配，因此模型自定义组名（如 `Special`）可直接命中。
 * 全部未命中 → 静默跳过（debug 留痕），不改变 idle。
 */
const ACTION_MOTION_GROUPS: Record<string, string[]> = {
  bow: ['bow', 'taphair', 'tapbody'],
  bye: ['bye', 'greet', 'wave', 'tapbody'],
  clap: ['clap', 'tapbody'],
  dance: ['dance', 'tapbody'],
  greet: ['greet', 'wave', 'tapbody'],
  hello: ['greet', 'wave', 'tapbody'],
  hi: ['greet', 'wave', 'tapbody'],
  hug: ['hug', 'tapbody'],
  laugh: ['laugh', 'taphead'],
  nod: ['nod', 'taphead'],
  shake: ['shake', 'tapbody'],
  shy: ['shy', 'taphead'],
  tap: ['tapbody'],
  wave: ['wave', 'tapbody'],
};

function normalizeGroupName(name: string): string {
  return name.toLowerCase().replace(/[-_\s]/g, '');
}

/**
 * 由动作标签解析到模型实际存在的 motion group 名；无匹配返回 null。
 *
 * 候选顺序：动作别称表（ACTION_MOTION_GROUPS）→ 标签名本身。
 * 组名比对忽略大小写与 `-`/`_`/空格差异。
 */
export function resolveActionMotionGroup(action: string, modelGroups: string[]): string | null {
  if (modelGroups.length === 0) return null;
  const candidates = [...(ACTION_MOTION_GROUPS[action.toLowerCase()] ?? []), action];
  for (const candidate of candidates) {
    const target = normalizeGroupName(candidate);
    if (!target) continue;
    const hit = modelGroups.find((group) => normalizeGroupName(group) === target);
    if (hit) return hit;
  }
  return null;
}

export class Live2DMotion {
  private model: Live2DModel | null = null;
  private config: MotionConfig = { ...DEFAULT_CONFIG };

  private emotionMotionMap: Record<EmotionType, string[]> = {
    happy: ['happy', 'joy', 'excited'],
    angry: ['angry', 'mad', 'frustrated'],
    sad: ['sad', 'cry', 'depressed'],
    surprised: ['surprised', 'shock', 'amazed'],
    relaxed: ['relaxed', 'calm', 'peaceful'],
    neutral: ['idle'],
  };

  private isSpeaking = false;
  private speechTimer = 0;

  bindModel(model: Live2DModel): void {
    this.model = model;
  }

  setConfig(config: Partial<MotionConfig>): void {
    this.config = { ...this.config, ...config };
  }

  setSpeaking(speaking: boolean): void {
    this.isSpeaking = speaking;
    if (speaking) {
      this.speechTimer = 0;
    }
  }

  triggerEmotionMotion(emotion: EmotionType): void {
    if (!this.model) return;
    if (Math.random() > this.config.emotionMotionProbability) return;

    const motionGroups = this.emotionMotionMap[emotion];
    if (!motionGroups || motionGroups.length === 0) return;

    const group = motionGroups[Math.floor(Math.random() * motionGroups.length)];
    this.tryStartMotion(group);
  }

  triggerNod(): void {
    if (!this.model) return;
    if (Math.random() > this.config.nodProbability) return;
    this.tryStartMotion('nod');
  }

  triggerWave(): void {
    if (!this.model) return;
    if (Math.random() > this.config.waveProbability) return;
    this.tryStartMotion('wave');
  }

  /**
   * 按 `[action:name]` 标签触发模型 motion group（最小可用映射）。
   *
   * 动作名由后端动作预设自由定义，映射策略：别称表 → 标签名直配 → 模型组名。
   * 未命中任何组时静默跳过并 debug 留痕——不抛错、不改变 idle 动画。
   */
  triggerActionMotion(action: string): void {
    const trimmed = action.trim();
    if (!trimmed) {
      console.debug('[live2d] 动作标签为空，跳过');
      return;
    }

    const motionManager = this.model?.internalModel?.motionManager;
    if (!motionManager) {
      console.debug('[live2d] 模型未就绪或无动作管理器，跳过动作:', trimmed);
      return;
    }

    const groups = Object.keys(
      (motionManager.definitions ?? {}) as Record<string, unknown>,
    );
    const group = resolveActionMotionGroup(trimmed, groups);
    if (!group) {
      console.debug('[live2d] 模型无匹配动作组，跳过:', trimmed, groups);
      return;
    }

    try {
      // 优先级 2 == MotionPriority.NORMAL（与 tryStartMotion 口径一致）
      void motionManager.startRandomMotion(group, 2).catch((error: unknown) => {
        console.debug('[live2d] 动作启动被忽略:', group, error);
      });
    } catch (error) {
      console.debug('[live2d] 动作启动异常，已忽略:', group, error);
    }
  }

  setFocus(x: number, y: number): void {
    if (!this.model) return;
    try {
      this.model.focus(x, y, false);
    } catch {
      // 模型不支持 focus 时跳过
    }
  }

  update(deltaTime: number): void {
    if (!this.model) return;

    if (this.isSpeaking) {
      this.speechTimer += deltaTime;

      // 说话中周期性点头
      if (this.speechTimer > 1.0) {
        this.triggerNod();
        this.speechTimer = 0;
      }

      // 说话中随机小动作
      if (Math.random() < this.config.speechMotionProbability * deltaTime) {
        this.tryStartMotion('talk');
      }
    }
  }

  private tryStartMotion(group: string): void {
    if (!this.model?.internalModel?.motionManager) return;

    try {
      const motionManager = this.model.internalModel.motionManager;
      if (motionManager.startRandomMotion) {
        motionManager.startRandomMotion(group, 2);
      }
    } catch {
      // 动作组不存在时跳过
    }
  }

  reset(): void {
    this.isSpeaking = false;
    this.speechTimer = 0;
  }
}
