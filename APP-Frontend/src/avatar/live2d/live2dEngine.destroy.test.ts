/**
 * destroyRuntime 幂等与释放口径单测（Live2D 侧对照 VRM 侧）。
 *
 * 用假 PIXI Application 隔离真实 WebGL 依赖，验证：
 * - app.destroy(true, {children, texture, textureSource}) 的释放参数不被弱化
 * - CPU 侧状态清空
 * - 幂等：重复 destroy 不抛错且不重复 destroy（PIXI Application.destroy 不可重入）
 *
 * 说明：引擎模块静态依赖 pixi.js，其模块求值阶段会探测 canvas.getContext；
 * jsdom 未实现该方法会打印 "Not implemented" 噪声。这里先打桩再动态导入。
 */
import { beforeAll, describe, expect, it, vi } from 'vitest';
import type { Live2DRuntimeState } from './live2dEngine';

let destroyRuntime: typeof import('./live2dEngine').destroyRuntime;

beforeAll(async () => {
  HTMLCanvasElement.prototype.getContext =
    (() => null) as typeof HTMLCanvasElement.prototype.getContext;
  ({ destroyRuntime } = await import('./live2dEngine'));
});

function makeRuntime() {
  const app = { destroy: vi.fn() };
  const runtime = {
    app,
    overlayCurrentParams: new Map([['ParamAngleX', 1]]),
    overlayTargetParams: new Map([['ParamAngleX', 1]]),
    baselineParams: new Map([['ParamAngleX', 0]]),
    trackedParamIds: new Set(['ParamAngleX']),
    resolvedBindingCache: new Map([['a.json', { mode: 'preset', params: {} }]]),
    nativeExpressions: [{ id: 'happy', binding: { mode: 'preset', params: {} } }],
    expressionMix: [{ key: 'happy', weight: 1 }],
    parameterOverrides: [{ id: 'ParamAngleX', value: 1 }],
    activeParams: new Map([['ParamAngleX', 1]]),
    disposed: false,
  } as unknown as Live2DRuntimeState;
  return { runtime, app };
}

describe('destroyRuntime (live2d)', () => {
  it('按 children/texture/textureSource 释放 PIXI Application 并清空 CPU 状态', () => {
    const { runtime, app } = makeRuntime();

    destroyRuntime(runtime);

    expect(app.destroy).toHaveBeenCalledTimes(1);
    expect(app.destroy).toHaveBeenCalledWith(true, {
      children: true,
      texture: true,
      textureSource: true,
    });
    expect(runtime.overlayCurrentParams.size).toBe(0);
    expect(runtime.overlayTargetParams.size).toBe(0);
    expect(runtime.baselineParams.size).toBe(0);
    expect(runtime.trackedParamIds.size).toBe(0);
    expect(runtime.resolvedBindingCache.size).toBe(0);
    expect(runtime.nativeExpressions.length).toBe(0);
    expect(runtime.expressionMix.length).toBe(0);
    expect(runtime.parameterOverrides.length).toBe(0);
    expect(runtime.activeParams).toBeNull();
  });

  it('幂等：重复 destroy 不抛错且不重复销毁 Application', () => {
    const { runtime, app } = makeRuntime();

    destroyRuntime(runtime);
    expect(() => destroyRuntime(runtime)).not.toThrow();
    expect(app.destroy).toHaveBeenCalledTimes(1);
  });

  it('Application.destroy 抛错时不向调用方传播（已释放上下文场景）', () => {
    const { runtime, app } = makeRuntime();
    app.destroy.mockImplementation(() => {
      throw new Error('context already lost');
    });

    expect(() => destroyRuntime(runtime)).not.toThrow();
    expect(runtime.disposed).toBe(true);
  });
});
