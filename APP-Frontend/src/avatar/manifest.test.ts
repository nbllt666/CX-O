/**
 * Live2D 合成清单表情映射 / 动作组映射单测。
 *
 * 回归背景：合成清单曾固定 `expressions: []`，引擎 expressionMap 为空导致每层
 * `continue`，[emotion:] / [action:] 标签全链路静默失效。本测试断言：
 * - 默认表情覆盖后端情绪枚举，happy 能选中且 preset 参数非空；
 * - neutral 参数为空（回落 idle）；
 * - 模型自带同名 expression 时生成 file 绑定（优先于默认预设）；
 * - 动作标签能解析到模型 motion group，无匹配组安全返回 null。
 */
import { describe, it, expect } from 'vitest';

import {
  buildLive2DNativeExpressions,
  createDefaultLive2DExpressions,
  createSyntheticLive2DManifest,
  createSyntheticVRMManifest,
} from './manifest';
import { resolveActionMotionGroup } from './live2d/live2dMotion';

/** 后端 emotion_parser.SUPPORTED_EMOTIONS */
const BACKEND_EMOTIONS = [
  'happy', 'sad', 'angry', 'surprised', 'fear',
  'disgust', 'neutral', 'excited', 'calm', 'whisper',
  'shout', 'laugh', 'cry', 'sigh', 'giggle',
];

/** 前端 tagParser.SUPPORTED_EMOTIONS 相对后端多出的 4 项 */
const TAG_PARSER_EXTRA_EMOTIONS = ['normal', 'fearful', 'disgusted', 'tender'];

describe('createSyntheticLive2DManifest 默认情绪表情', () => {
  it('emotion=happy 时 expressionMap 非空且选中 happy（preset 参数非空）', () => {
    const manifest = createSyntheticLive2DManifest('/models/demo/demo.model3.json', 1);
    const expressionMap = new Map(manifest.expressions.map((item) => [item.id, item]));

    expect(expressionMap.size).toBeGreaterThan(0);

    const happy = expressionMap.get('happy');
    expect(happy).toBeDefined();
    expect(happy?.binding.mode).toBe('preset');

    const params = happy?.binding.mode === 'preset' ? happy.binding.params : {};
    expect(Object.keys(params).length).toBeGreaterThan(0);
  });

  it('覆盖后端情绪枚举与前端扩展情绪，无缺失键', () => {
    const ids = new Set(createDefaultLive2DExpressions().map((item) => item.id));
    for (const emotion of [...BACKEND_EMOTIONS, ...TAG_PARSER_EXTRA_EMOTIONS]) {
      expect(ids.has(emotion)).toBe(true);
    }
  });

  it('neutral / normal 参数为空 → 引擎无 overlay，回落 idle', () => {
    const expressionMap = new Map(
      createDefaultLive2DExpressions().map((item) => [item.id, item]),
    );
    for (const emotion of ['neutral', 'normal']) {
      const item = expressionMap.get(emotion);
      expect(item?.binding.mode).toBe('preset');
      const params = item?.binding.mode === 'preset' ? item.binding.params : { x: 1 };
      expect(Object.keys(params)).toHaveLength(0);
    }
  });

  it('每次调用返回独立副本（避免调用方修改污染默认表）', () => {
    const first = createDefaultLive2DExpressions();
    const second = createDefaultLive2DExpressions();
    const firstHappy = first.find((item) => item.id === 'happy');
    if (firstHappy?.binding.mode === 'preset') {
      firstHappy.binding.params.ParamMouthForm = 0;
    }
    const secondHappy = second.find((item) => item.id === 'happy');
    const value =
      secondHappy?.binding.mode === 'preset'
        ? secondHappy.binding.params.ParamMouthForm
        : undefined;
    expect(value).not.toBe(0);
  });
});

describe('VRM 合成清单', () => {
  it('不注入 Live2D 默认表情（VRM 分支行为不变）', () => {
    const manifest = createSyntheticVRMManifest('/models/CX-OPEN.vrm');
    expect(manifest.expressions).toHaveLength(0);
    expect(manifest.avatarType).toBe('vrm');
  });
});

describe('buildLive2DNativeExpressions 模型原生表情优先', () => {
  it('模型声明 Smile 时生成 happy 的 file 绑定（绝对路径）', () => {
    const native = buildLive2DNativeExpressions(
      [{ Name: 'Smile', File: 'expressions/smile.exp3.json' }],
      '/models/demo/demo.model3.json',
    );
    const happy = native.find((item) => item.id === 'happy');
    expect(happy?.binding).toEqual({
      mode: 'file',
      file: '/models/demo/expressions/smile.exp3.json',
    });
  });

  it('未命中情绪别名的声明被忽略；缺 Name/File 的声明被跳过', () => {
    const native = buildLive2DNativeExpressions(
      [
        { Name: 'zzz_custom', File: 'expressions/zzz.exp3.json' },
        { Name: 'Smile' },
        { File: 'expressions/orphan.exp3.json' },
      ],
      '/models/demo/demo.model3.json',
    );
    expect(native).toHaveLength(0);
  });

  it('无模型声明时返回空数组（回落默认预设）', () => {
    expect(buildLive2DNativeExpressions(undefined, '/models/demo/demo.model3.json')).toHaveLength(0);
    expect(buildLive2DNativeExpressions([], '/models/demo/demo.model3.json')).toHaveLength(0);
  });
});

describe('resolveActionMotionGroup 动作映射', () => {
  it('别称表命中模型动作组（tap_body ≡ TapBody）', () => {
    expect(resolveActionMotionGroup('wave', ['Idle', 'TapBody'])).toBe('TapBody');
  });

  it('标签名与模型组名直配（大小写不敏感）', () => {
    expect(resolveActionMotionGroup('Special', ['Idle', 'Special'])).toBe('Special');
    expect(resolveActionMotionGroup('nod', ['Idle', 'TapHead'])).toBe('TapHead');
  });

  it('模型无对应动作组时返回 null（调用方安全跳过）', () => {
    expect(resolveActionMotionGroup('unknown_action', ['Idle'])).toBeNull();
    expect(resolveActionMotionGroup('wave', [])).toBeNull();
  });
});
