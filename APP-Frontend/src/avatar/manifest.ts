/**
 * 头像清单合成：由设置项（modelPath / scale / 偏移）构造 AvatarManifest。
 *
 * 桌宠窗默认消费本地 public/models 下的模型资产，无服务端清单；
 * 合成清单的 transform 字段口径对齐 CX-O-Frontend 各查看器的 createSyntheticManifest。
 */
import type { AvatarExpression, AvatarManifest } from './types';
import { DEFAULT_BONE_CONTROLS } from './vrm/boneControlCatalog';

/** 恐惧 / 厌恶参数组（fear|fearful、disgust|disgusted 共用，避免数据表重复） */
const FEAR_PARAMS: Record<string, number> = {
  ParamBrowLForm: 0.6,
  ParamBrowLY: 0.5,
  ParamBrowRForm: 0.6,
  ParamBrowRY: 0.5,
  ParamEyeLOpen: 0.95,
  ParamEyeROpen: 0.95,
  ParamMouthForm: -0.4,
  ParamMouthOpenY: 0.35,
};

const DISGUST_PARAMS: Record<string, number> = {
  ParamBrowLForm: -0.5,
  ParamBrowLY: -0.6,
  ParamBrowRForm: -0.5,
  ParamBrowRY: -0.6,
  ParamEyeLOpen: 0.55,
  ParamEyeROpen: 0.55,
  ParamMouthForm: -0.8,
};

/**
 * Live2D 情绪 → Cubism 标准参数预设（回落层）。
 *
 * 键集合 = 后端 `emotion_parser.SUPPORTED_EMOTIONS` ∪ 前端 `tagParser.SUPPORTED_EMOTIONS`
 * （后端 15 项 + normal/fearful/disgusted/tender），保证任一合法 `[emotion:x]` 都有映射，
 * 不再因合成清单 `expressions: []` 导致引擎 expressionMap 为空、每层 continue 的全链路静默失效。
 *
 * - 数值取 Cubism 标准参数范围（多数 -1~1 / 0~1）的中高幅度；
 * - 模型缺少某参数时，引擎侧 `setParameterValueById` 为无副作用空操作；
 * - `neutral` / `normal` 参数为空 → 不产生 overlay，引擎自然回落到 idle。
 */
const LIVE2D_EMOTION_PRESETS: Record<string, Record<string, number>> = {
  angry: {
    ParamBrowLForm: -0.5,
    ParamBrowLY: -0.7,
    ParamBrowRForm: -0.5,
    ParamBrowRY: -0.7,
    ParamEyeLSmile: 0,
    ParamEyeRSmile: 0,
    ParamMouthForm: -0.6,
  },
  calm: {
    ParamBrowLY: 0.1,
    ParamBrowRY: 0.1,
    ParamEyeLOpen: 0.8,
    ParamEyeROpen: 0.8,
    ParamMouthForm: 0.2,
  },
  cry: {
    ParamBrowLForm: -0.4,
    ParamBrowLY: -0.5,
    ParamBrowRForm: -0.4,
    ParamBrowRY: -0.5,
    ParamEyeLOpen: 0.6,
    ParamEyeROpen: 0.6,
    ParamMouthForm: -0.7,
    ParamMouthOpenY: 0.2,
    ParamTear: 0.8,
  },
  disgust: { ...DISGUST_PARAMS },
  disgusted: { ...DISGUST_PARAMS },
  excited: {
    ParamBrowLY: 0.5,
    ParamBrowRY: 0.5,
    ParamCheek: 0.6,
    ParamEyeLSmile: 0.8,
    ParamEyeRSmile: 0.8,
    ParamMouthForm: 0.9,
    ParamMouthOpenY: 0.35,
  },
  fear: { ...FEAR_PARAMS },
  fearful: { ...FEAR_PARAMS },
  giggle: {
    ParamBrowLY: 0.35,
    ParamBrowRY: 0.35,
    ParamCheek: 0.5,
    ParamEyeLSmile: 0.85,
    ParamEyeRSmile: 0.85,
    ParamMouthForm: 0.85,
    ParamMouthOpenY: 0.3,
  },
  happy: {
    ParamBrowLY: 0.35,
    ParamBrowRY: 0.35,
    ParamCheek: 0.45,
    ParamEyeLSmile: 0.7,
    ParamEyeRSmile: 0.7,
    ParamMouthForm: 0.85,
  },
  laugh: {
    ParamBrowLY: 0.4,
    ParamBrowRY: 0.4,
    ParamCheek: 0.55,
    ParamEyeLSmile: 0.9,
    ParamEyeRSmile: 0.9,
    ParamMouthForm: 0.9,
    ParamMouthOpenY: 0.6,
  },
  neutral: {},
  normal: {},
  sad: {
    ParamBrowLForm: -0.3,
    ParamBrowLY: -0.5,
    ParamBrowRForm: -0.3,
    ParamBrowRY: -0.5,
    ParamEyeLOpen: 0.7,
    ParamEyeROpen: 0.7,
    ParamMouthForm: -0.7,
  },
  shout: {
    ParamBrowLY: -0.5,
    ParamBrowRY: -0.5,
    ParamEyeLOpen: 0.85,
    ParamEyeROpen: 0.85,
    ParamMouthForm: -0.2,
    ParamMouthOpenY: 0.85,
  },
  sigh: {
    ParamBrowLY: -0.2,
    ParamBrowRY: -0.2,
    ParamEyeLOpen: 0.6,
    ParamEyeROpen: 0.6,
    ParamMouthForm: -0.3,
    ParamMouthOpenY: 0.2,
  },
  surprised: {
    ParamBrowLY: 0.8,
    ParamBrowRY: 0.8,
    ParamEyeLOpen: 1,
    ParamEyeROpen: 1,
    ParamMouthForm: 0.1,
    ParamMouthOpenY: 0.5,
  },
  tender: {
    ParamBrowLY: 0.15,
    ParamBrowRY: 0.15,
    ParamCheek: 0.25,
    ParamEyeLSmile: 0.35,
    ParamEyeRSmile: 0.35,
    ParamMouthForm: 0.5,
  },
  whisper: {
    ParamBrowLY: 0.1,
    ParamBrowRY: 0.1,
    ParamEyeLOpen: 0.75,
    ParamEyeROpen: 0.75,
    ParamMouthForm: 0.1,
    ParamMouthOpenY: 0.12,
  },
};

/**
 * 情绪 → 模型自带 expression 的常见命名（小写比对，命中则优先于参数回落）。
 * 仅用于 `buildLive2DNativeExpressions` 的模型声明匹配。
 */
const LIVE2D_EMOTION_ALIASES: Record<string, string[]> = {
  angry: ['angry', 'anger', 'mad'],
  calm: ['calm', 'relaxed', 'peaceful'],
  cry: ['cry', 'crying', 'tear'],
  disgust: ['disgust', 'sick'],
  disgusted: ['disgusted', 'disgust'],
  excited: ['excited', 'exciting'],
  fear: ['fear', 'scared', 'afraid'],
  fearful: ['fearful', 'fear'],
  giggle: ['giggle', 'giggling'],
  happy: ['happy', 'joy', 'smile'],
  laugh: ['laugh', 'laughing'],
  neutral: ['neutral', 'default', 'idle'],
  normal: ['normal', 'default'],
  sad: ['sad', 'sadness', 'sorrow'],
  shout: ['shout', 'yell'],
  sigh: ['sigh', 'tired'],
  surprised: ['surprised', 'surprise', 'shock'],
  tender: ['tender', 'gentle', 'love'],
  whisper: ['whisper'],
};

/** 合成清单的默认表情集（情绪键 → Cubism 参数预设），每次返回独立副本 */
export function createDefaultLive2DExpressions(): AvatarExpression[] {
  return Object.entries(LIVE2D_EMOTION_PRESETS).map(([emotion, params]) => ({
    id: emotion,
    label: emotion,
    kind: 'emotion' as const,
    prompt: `[emotion:${emotion}]`,
    binding: { mode: 'preset' as const, params: { ...params } },
  }));
}

/** 模型 model3.json 中 FileReferences.Expressions 的最小声明面 */
export type Live2DModelExpressionSpec = {
  Name?: string;
  File?: string;
};

/**
 * 由模型自带 expression 声明构造情绪绑定（优先于默认参数回落）。
 *
 * 模型声明 `{Name: "Smile", File: "expressions/smile.exp3.json"}` 时，情绪 happy 的
 * 别名命中 smile → 生成 `{id: 'happy', binding: {mode: 'file', file: <绝对路径>}}`，
 * 引擎据此读取 expression 文件里的参数并在 overlay 中优先覆盖默认预设。
 * 未命中任何情绪别名的模型声明直接忽略（不污染情绪键）。
 */
export function buildLive2DNativeExpressions(
  specs: Live2DModelExpressionSpec[] | undefined,
  modelJson: string,
): AvatarExpression[] {
  if (!specs || specs.length === 0) return [];

  const modelDirectory = modelJson.slice(0, modelJson.lastIndexOf('/') + 1);
  const fileByName = new Map<string, string>();
  for (const spec of specs) {
    if (!spec?.Name || !spec?.File) continue;
    fileByName.set(spec.Name.toLowerCase(), `${modelDirectory}${spec.File.replace(/^\.\//, '')}`);
  }
  if (fileByName.size === 0) return [];

  const resolved: AvatarExpression[] = [];
  for (const [emotion, aliases] of Object.entries(LIVE2D_EMOTION_ALIASES)) {
    const matched = aliases.find((alias) => fileByName.has(alias));
    if (!matched) continue;
    resolved.push({
      id: emotion,
      label: emotion,
      kind: 'emotion',
      prompt: `[emotion:${emotion}]`,
      binding: { mode: 'file', file: fileByName.get(matched)! },
      aliases: [matched],
    });
  }
  return resolved;
}

/** Live2D 合成清单（对齐参考查看器：modelTransform.scale 固定 8 倍基线） */
export function createSyntheticLive2DManifest(
  modelJson: string,
  scale: number,
  xOffset = 0,
  yOffset = 0,
): AvatarManifest {
  return {
    id: 'synthetic-live2d',
    name: 'Live2D Model',
    summary: '',
    persona: { tone: '', traits: [], styleRules: [] },
    modelJson,
    scaleMultiplier: scale,
    verticalOffset: 0.08,
    modelTransform: {
      scale: 8,
      offsetX: xOffset / 400,
      offsetY: yOffset / 400 + 1.3,
    },
    transformDefaults: { scale: 1, offsetX: 0, offsetY: 0 },
    expressions: createDefaultLive2DExpressions(),
    parameterControls: [],
    avatarType: 'live2d',
  };
}

/** VRM 合成清单（scale 直接乘入模型缩放，position 前两位映射平面偏移） */
export function createSyntheticVRMManifest(
  modelPath: string,
  scale = 1,
  position: [number, number, number] = [0, 0, 0],
): AvatarManifest {
  return {
    id: 'synthetic-vrm',
    name: 'VRM Model',
    summary: '',
    persona: { tone: '', traits: [], styleRules: [] },
    modelJson: modelPath,
    scaleMultiplier: 1,
    verticalOffset: 0,
    modelTransform: {
      scale,
      offsetX: position[0],
      offsetY: position[1],
    },
    transformDefaults: { scale: 1, offsetX: 0, offsetY: 0 },
    expressions: [],
    parameterControls: [],
    boneControls: DEFAULT_BONE_CONTROLS,
    avatarType: 'vrm',
  };
}
