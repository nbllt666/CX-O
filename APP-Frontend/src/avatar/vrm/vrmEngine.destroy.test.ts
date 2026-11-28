/**
 * destroyRuntime 资源释放单测。
 *
 * 用假 runtime（真实 THREE 场景 + mock renderer/canvas）验证：
 * - 几何 / 材质 / 贴图（含多材质数组、ShaderMaterial.uniforms 中的贴图）全部 dispose
 * - renderer.dispose 后调用 forceContextLoss（顺序）
 * - 画布绘制缓冲归零、CPU 侧缓存清空
 * - 幂等：重复 destroy 不抛错且不重复释放
 */
import * as THREE from 'three';
import { describe, expect, it, vi } from 'vitest';
import { destroyRuntime, type VRMRuntimeState } from './vrmEngine';

function trackDispose(target: {
  addEventListener: (type: 'dispose', fn: () => void) => void;
}): { count: number } {
  const tracker = { count: 0 };
  target.addEventListener('dispose', () => {
    tracker.count += 1;
  });
  return tracker;
}

function makeRuntime() {
  const scene = new THREE.Scene();

  const sharedTexture = new THREE.Texture();
  const normalTexture = new THREE.Texture();
  const uniformTexture = new THREE.Texture();
  const sharedTextureTracker = trackDispose(sharedTexture);
  const normalTextureTracker = trackDispose(normalTexture);
  const uniformTextureTracker = trackDispose(uniformTexture);

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, 0, 1, 1, 1, 2, 2, 2], 3));
  const geometryTracker = trackDispose(geometry);

  // 同一贴图同时挂在 map 与 aoMap → 只应释放一次（去重）
  const standardMaterial = new THREE.MeshStandardMaterial({
    map: sharedTexture,
    aoMap: sharedTexture,
    normalMap: normalTexture,
  });
  const shaderMaterial = new THREE.ShaderMaterial({
    uniforms: { uMap: { value: uniformTexture }, uCount: { value: 1 } },
  });
  const standardDispose = vi.spyOn(standardMaterial, 'dispose');
  const shaderDispose = vi.spyOn(shaderMaterial, 'dispose');

  const mesh = new THREE.Mesh(geometry, standardMaterial);
  const shaderMesh = new THREE.Mesh(new THREE.BufferGeometry(), shaderMaterial);
  const multiMaterialMesh = new THREE.Mesh(new THREE.BufferGeometry(), [
    new THREE.MeshBasicMaterial(),
    new THREE.MeshBasicMaterial(),
  ]);
  const multiMaterials = multiMaterialMesh.material as THREE.Material[];
  const multiMaterialSpies = multiMaterials.map((material) => vi.spyOn(material, 'dispose'));

  // 骨骼贴图（SkinnedMesh 的 Skeleton）应随场景释放
  const skeleton = new THREE.Skeleton([new THREE.Bone()]);
  const skeletonDispose = vi.spyOn(skeleton, 'dispose');
  const skinnedMesh = new THREE.SkinnedMesh(new THREE.BufferGeometry(), new THREE.MeshBasicMaterial());
  skinnedMesh.skeleton = skeleton;

  const vrmScene = new THREE.Group();
  vrmScene.add(mesh, shaderMesh, multiMaterialMesh, skinnedMesh);
  scene.add(vrmScene);
  scene.add(new THREE.DirectionalLight(0xffffff, 1));

  const renderer = {
    dispose: vi.fn(),
    forceContextLoss: vi.fn(),
  };
  const canvas = { width: 512, height: 512 } as HTMLCanvasElement;

  const runtime = {
    vrm: { scene: vrmScene },
    scene,
    camera: new THREE.PerspectiveCamera(),
    renderer,
    canvas,
    animation: { reset: vi.fn() },
    lipSync: { reset: vi.fn() },
    blendInterpolator: { reset: vi.fn() },
    trackedBlendShapeNames: new Set(['Aa']),
    overlayCurrentValues: new Map([['Aa', 1]]),
    overlayTargetValues: new Map([['Aa', 1]]),
    baselineValues: new Map([['Aa', 0]]),
    resolvedBindingCache: new Map([['a.json', { mode: 'preset', params: {} }]]),
    heldBones: new Map([['head', { x: 0, y: 0, z: 0 }]]),
    boneHoldTimers: new Map([['head', 1]]),
    boneTransitionSpeeds: new Map([['head', 1]]),
    boneCurrentRotations: new Map([['head', { x: 0, y: 0, z: 0 }]]),
    boneTargetRotations: new Map([['head', { x: 0, y: 0, z: 0 }]]),
    bonePidControllers: new Map([['head', {}]]),
    bangBones: [new THREE.Object3D()],
    activeExpressionMix: [{ key: 'happy', weight: 1 }],
    parameterOverrides: [{ id: 'Aa', value: 1 }],
    animationFrameId: 0,
    disposed: false,
  } as unknown as VRMRuntimeState;

  return {
    runtime,
    renderer,
    canvas,
    geometryTracker,
    sharedTextureTracker,
    normalTextureTracker,
    uniformTextureTracker,
    standardDispose,
    shaderDispose,
    multiMaterialSpies,
    skeletonDispose,
  };
}

describe('destroyRuntime', () => {
  it('释放几何、材质与贴图（含多材质数组与 uniforms 贴图，共享贴图去重）', () => {
    const ctx = makeRuntime();

    destroyRuntime(ctx.runtime);

    expect(ctx.geometryTracker.count).toBe(1);
    expect(ctx.sharedTextureTracker.count).toBe(1);
    expect(ctx.normalTextureTracker.count).toBe(1);
    expect(ctx.uniformTextureTracker.count).toBe(1);
    expect(ctx.standardDispose).toHaveBeenCalledTimes(1);
    expect(ctx.shaderDispose).toHaveBeenCalledTimes(1);
    ctx.multiMaterialSpies.forEach((spy) => expect(spy).toHaveBeenCalledTimes(1));
    expect(ctx.skeletonDispose).toHaveBeenCalledTimes(1);
  });

  it('renderer.dispose 之后调用 forceContextLoss，并归零画布绘制缓冲', () => {
    const ctx = makeRuntime();

    destroyRuntime(ctx.runtime);

    expect(ctx.renderer.dispose).toHaveBeenCalledTimes(1);
    expect(ctx.renderer.forceContextLoss).toHaveBeenCalledTimes(1);
    expect(ctx.renderer.dispose.mock.invocationCallOrder[0]).toBeLessThan(
      ctx.renderer.forceContextLoss.mock.invocationCallOrder[0],
    );
    expect(ctx.canvas.width).toBe(0);
    expect(ctx.canvas.height).toBe(0);
  });

  it('清空 CPU 侧状态（缓存 / 骨骼 / 刘海引用 / 表情层）', () => {
    const ctx = makeRuntime();

    destroyRuntime(ctx.runtime);

    expect(ctx.runtime.trackedBlendShapeNames.size).toBe(0);
    expect(ctx.runtime.overlayCurrentValues.size).toBe(0);
    expect(ctx.runtime.overlayTargetValues.size).toBe(0);
    expect(ctx.runtime.baselineValues.size).toBe(0);
    expect(ctx.runtime.resolvedBindingCache.size).toBe(0);
    expect(ctx.runtime.heldBones.size).toBe(0);
    expect(ctx.runtime.boneHoldTimers.size).toBe(0);
    expect(ctx.runtime.boneTransitionSpeeds.size).toBe(0);
    expect(ctx.runtime.boneCurrentRotations.size).toBe(0);
    expect(ctx.runtime.boneTargetRotations.size).toBe(0);
    expect(ctx.runtime.bonePidControllers.size).toBe(0);
    expect(ctx.runtime.bangBones.length).toBe(0);
    expect(ctx.runtime.activeExpressionMix.length).toBe(0);
    expect(ctx.runtime.parameterOverrides.length).toBe(0);
    expect(ctx.runtime.animation.reset).toHaveBeenCalledTimes(1);
    expect(ctx.runtime.lipSync.reset).toHaveBeenCalledTimes(1);
    expect(ctx.runtime.blendInterpolator.reset).toHaveBeenCalledTimes(1);
  });

  it('幂等：重复 destroy 不抛错且不重复释放渲染器/贴图', () => {
    const ctx = makeRuntime();

    destroyRuntime(ctx.runtime);
    expect(() => destroyRuntime(ctx.runtime)).not.toThrow();

    expect(ctx.renderer.dispose).toHaveBeenCalledTimes(1);
    expect(ctx.renderer.forceContextLoss).toHaveBeenCalledTimes(1);
    expect(ctx.sharedTextureTracker.count).toBe(1);
    expect(ctx.standardDispose).toHaveBeenCalledTimes(1);
    expect(ctx.runtime.animation.reset).toHaveBeenCalledTimes(1);
  });
});
