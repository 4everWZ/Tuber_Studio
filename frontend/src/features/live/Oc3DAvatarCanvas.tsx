import { useEffect, useRef } from "react";
import * as THREE from "three";
import { GLTFLoader } from "three/examples/jsm/loaders/GLTFLoader.js";
import { studioPath } from "@/shared/api/client";
import type { PlaybackSnapshot } from "./types";

export interface Oc3DAvatarCanvasProps {
  modelUrl: string;
  variant: string;
  layoutMode?: "stage" | "pip";
  playback?: PlaybackSnapshot | null;
  readMouth?: () => number | undefined;
  characterName?: string;
  reducedMotion?: boolean;
  className?: string;
  onActive?: (active: boolean) => void;
  onError?: (failedUrl: string) => void;
}

interface MorphBinding {
  influences: number[];
  dict: Record<string, number>;
}

const EMOTION_MORPH_MAP: Record<string, Record<string, number>> = {
  happy: {
    EA_happy_eye: 0.25,
    EA_happy_mouth: 0.65,
    EA_brow_happy: 0.55,
    Fcl_MTH_Joy: 0.65,
    Fcl_BRW_Joy: 0.45,
  },
  joy: {
    EA_happy_eye: 0.85,
    EA_happy_mouth: 0.75,
    EA_brow_happy: 0.75,
    Fcl_ALL_Joy: 0.85,
  },
  fun: {
    EA_happy_eye: 0.7,
    EA_relaxed_mouth: 0.65,
    EA_brow_happy: 0.6,
    Fcl_ALL_Fun: 0.8,
  },
  smile: {
    EA_happy_eye: 0.65,
    EA_happy_mouth: 0.7,
    EA_brow_happy: 0.55,
    Fcl_EYE_Joy: 0.7,
    Fcl_MTH_Joy: 0.7,
  },
  angry: {
    EA_angry_eye: 0.85,
    EA_angry_mouth: 0.75,
    EA_brow_angry: 0.85,
    Fcl_ALL_Angry: 0.85,
  },
  sad: {
    EA_sad_eye: 0.85,
    EA_sad_mouth: 0.75,
    EA_brow_sad: 0.85,
    Fcl_ALL_Sorrow: 0.85,
  },
  sorrow: {
    EA_sad_eye: 0.85,
    EA_sad_mouth: 0.75,
    EA_brow_sad: 0.85,
    Fcl_ALL_Sorrow: 0.85,
  },
  relaxed: {
    EA_relaxed_eye: 0.75,
    EA_relaxed_mouth: 0.65,
    EA_brow_relaxed: 0.75,
    Fcl_EYE_Fun: 0.65,
    Fcl_BRW_Fun: 0.65,
  },
  calm: {
    EA_relaxed_eye: 0.6,
    EA_relaxed_mouth: 0.5,
    EA_brow_relaxed: 0.6,
    Fcl_EYE_Fun: 0.5,
  },
  surprised: {
    EA_surprised_eye: 0.85,
    EA_surprised_mouth: 0.7,
    EA_brow_surprised: 0.85,
    Fcl_ALL_Surprised: 0.85,
  },
  shock: {
    EA_surprised_eye: 0.9,
    EA_surprised_mouth: 0.8,
    EA_brow_surprised: 0.9,
    Fcl_ALL_Surprised: 0.9,
  },
};

function findLandmarkY(root: THREE.Object3D, keywords: string[]): number | null {
  const pos = new THREE.Vector3();
  let found: number | null = null;
  root.traverse((obj) => {
    if (found !== null) return;
    if (!(obj as THREE.Bone).isBone) return;
    const lower = obj.name.toLowerCase();
    if (keywords.some((kw) => lower === kw || lower.includes(kw))) {
      obj.getWorldPosition(pos);
      found = pos.y;
    }
  });
  return found;
}

function frameCamera(
  camera: THREE.PerspectiveCamera,
  root: THREE.Object3D,
  width: number,
  height: number,
  layoutMode: "stage" | "pip"
): void {
  root.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(root);
  if (box.isEmpty()) return;

  const size = new THREE.Vector3();
  const center = new THREE.Vector3();
  box.getSize(size);
  box.getCenter(center);

  const aspect = width > 0 && height > 0 ? width / height : 1;
  camera.aspect = aspect;

  let bottomY = box.min.y;
  let topY = box.max.y;

  if (layoutMode === "pip") {
    // Chest-up portrait framing for compact 360x360 game PiP
    const chestY = findLandmarkY(root, ["chest", "upperchest", "j_bip_c_chest", "spine"]);
    const headY = findLandmarkY(root, ["head", "j_bip_c_head"]);
    const fallbackBottom = box.max.y - size.y * 0.42;
    if (chestY !== null && headY !== null && headY > chestY) {
      bottomY = Math.max(box.min.y, chestY - (headY - chestY) * 0.22);
    } else {
      bottomY = fallbackBottom;
    }
    const span = Math.max(0.25, topY - bottomY);
    bottomY -= span * 0.03;
    topY += span * 0.12;
  } else {
    // Full silhouette framing (head/ahoge to whale tail flukes) for chat & karaoke
    const span = Math.max(0.4, topY - bottomY);
    bottomY -= span * 0.03;
    topY += span * 0.07;
  }

  const targetY = (bottomY + topY) * 0.5;
  const halfHeight = (topY - bottomY) * 0.5;
  const halfVRad = THREE.MathUtils.degToRad(camera.fov * 0.5);
  const distV = halfHeight / Math.tan(halfVRad);

  const widthFactor = layoutMode === "pip" ? 0.34 : 0.56;
  const halfWidth = Math.max(size.x * widthFactor, halfHeight * 0.45);
  const tanH = Math.tan(halfVRad) * Math.max(0.5, aspect);
  const distH = halfWidth / tanH;

  const distance = Math.max(distV, distH) * 1.02;
  camera.position.set(center.x, targetY, center.z + distance);
  camera.near = Math.max(0.05, distance * 0.05);
  camera.far = Math.max(20, distance * 10);
  camera.lookAt(center.x, targetY, center.z);
  camera.updateProjectionMatrix();
}

function collectMorphBindings(root: THREE.Object3D): MorphBinding[] {
  const list: MorphBinding[] = [];
  root.traverse((obj) => {
    const mesh = obj as THREE.Mesh;
    if (mesh.isMesh && mesh.morphTargetDictionary && mesh.morphTargetInfluences) {
      list.push({
        influences: mesh.morphTargetInfluences,
        dict: mesh.morphTargetDictionary,
      });
    }
  });
  return list;
}

function setMorphWeight(bindings: MorphBinding[], key: string, weight: number): void {
  for (const b of bindings) {
    const idx = b.dict[key];
    if (idx !== undefined) {
      b.influences[idx] = weight;
    }
  }
}

export function Oc3DAvatarCanvas({
  modelUrl,
  variant,
  layoutMode = "stage",
  playback,
  readMouth,
  characterName = "Aqua",
  reducedMotion = false,
  className,
  onActive,
  onError,
}: Oc3DAvatarCanvasProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const playbackRef = useRef<PlaybackSnapshot | null | undefined>(playback);
  const readMouthRef = useRef<(() => number | undefined) | undefined>(readMouth);
  const reducedMotionRef = useRef(reducedMotion);
  const layoutModeRef = useRef(layoutMode);
  const onActiveRef = useRef(onActive);
  const onErrorRef = useRef(onError);
  const loadedRootRef = useRef<THREE.Object3D | null>(null);
  const cameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);

  playbackRef.current = playback;
  readMouthRef.current = readMouth;
  reducedMotionRef.current = reducedMotion;
  layoutModeRef.current = layoutMode;
  onActiveRef.current = onActive;
  onErrorRef.current = onError;

  // Re-frame camera cleanly when layoutMode switches between stage and pip
  useEffect(() => {
    const canvas = canvasRef.current;
    const parent = canvas?.parentElement;
    const root = loadedRootRef.current;
    const cam = cameraRef.current;
    const renderer = rendererRef.current;
    if (!canvas || !parent || !root || !cam || !renderer) return;
    const w = parent.clientWidth || 640;
    const h = parent.clientHeight || 640;
    renderer.setSize(w, h, false);
    frameCamera(cam, root, w, h, layoutMode);
  }, [layoutMode]);

  useEffect(() => {
    const canvas = canvasRef.current;
    const parent = canvas?.parentElement;
    if (!canvas || !parent) return undefined;

    let disposed = false;
    let rafId = 0;
    let observer: ResizeObserver | null = null;
    let renderer: THREE.WebGLRenderer | null = null;
    let mixer: THREE.AnimationMixer | null = null;
    let loadedScene: THREE.Object3D | null = null;
    let morphBindings: MorphBinding[] = [];
    const trackedEmotionKeys = new Set<string>();
    for (const map of Object.values(EMOTION_MORPH_MAP)) {
      for (const k of Object.keys(map)) trackedEmotionKeys.add(k);
    }

    const disposeResources = () => {
      disposed = true;
      delete canvas.dataset.oc3dReady;
      if (rafId) cancelAnimationFrame(rafId);
      rafId = 0;
      observer?.disconnect();
      observer = null;
      if (loadedScene) {
        loadedScene.traverse((obj) => {
          const mesh = obj as THREE.Mesh;
          if (mesh.isMesh) {
            mesh.geometry?.dispose();
            const mats = Array.isArray(mesh.material) ? mesh.material : [mesh.material];
            for (const mat of mats) {
              if (!mat) continue;
              const std = mat as THREE.MeshStandardMaterial;
              std.map?.dispose();
              std.emissiveMap?.dispose();
              mat.dispose();
            }
          }
        });
      }
      loadedRootRef.current = null;
      cameraRef.current = null;
      rendererRef.current = null;
      renderer?.dispose();
      renderer = null;
    };

    const fail = () => {
      if (disposed) return;
      disposeResources();
      onActiveRef.current?.(false);
      onErrorRef.current?.(studioPath(modelUrl));
    };

    try {
      renderer = new THREE.WebGLRenderer({
        canvas,
        alpha: true,
        antialias: true,
        powerPreference: "high-performance",
      });
    } catch {
      fail();
      return undefined;
    }

    renderer.setClearColor(0x000000, 0);
    renderer.setPixelRatio(Math.min(typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1, 2));
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    renderer.toneMapping = THREE.NoToneMapping;
    rendererRef.current = renderer;

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(30, 1, 0.05, 50);
    cameraRef.current = camera;

    // Bright, soft anime studio lighting
    const hemiLight = new THREE.HemisphereLight(0xf6fbff, 0x9ec5e8, 1.35);
    scene.add(hemiLight);

    const keyLight = new THREE.DirectionalLight(0xfffaf4, 1.1);
    keyLight.position.set(1.4, 2.2, 3.0);
    scene.add(keyLight);

    const fillLight = new THREE.DirectionalLight(0xe0f2fe, 0.65);
    fillLight.position.set(-2.0, 1.4, 2.4);
    scene.add(fillLight);

    const rimLight = new THREE.DirectionalLight(0x7dd3fc, 0.75);
    rimLight.position.set(0.0, 2.0, -2.5);
    scene.add(rimLight);

    const updateSize = () => {
      if (disposed || !renderer) return;
      const w = parent.clientWidth || 640;
      const h = parent.clientHeight || 640;
      renderer.setSize(w, h, false);
      if (loadedScene) {
        frameCamera(camera, loadedScene, w, h, layoutModeRef.current);
      } else {
        camera.aspect = w / h;
        camera.updateProjectionMatrix();
      }
    };

    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(() => updateSize());
      observer.observe(parent);
    }

    const onContextLost = (event: Event) => {
      event.preventDefault();
      fail();
    };
    canvas.addEventListener("webglcontextlost", onContextLost);

    const loader = new GLTFLoader();
    const resolvedUrl = studioPath(modelUrl);
    loader.load(
      resolvedUrl,
      (gltf) => {
        if (disposed) return;
        loadedScene = gltf.scene;
        loadedRootRef.current = loadedScene;
        scene.add(loadedScene);
        morphBindings = collectMorphBindings(loadedScene);

        if (gltf.animations && gltf.animations.length > 0) {
          mixer = new THREE.AnimationMixer(loadedScene);
          const primary =
            gltf.animations.find((clip) => /primary|idle/i.test(clip.name)) || gltf.animations[0];
          const action = mixer.clipAction(primary);
          action.play();
        }

        updateSize();
        onActiveRef.current?.(true);

        let lastTime = performance.now();
        let smoothedMouth = 0;
        const blinkStartOffset = performance.now();

        const renderFrame = (now: number) => {
          if (disposed || !renderer) return;
          const dt = Math.min(0.1, Math.max(0, (now - lastTime) / 1000));
          lastTime = now;

          if (mixer && !reducedMotionRef.current) {
            mixer.update(dt);
          }

          // Compute real-time blink (140ms every 4000ms)
          let blinkWeight = 0;
          if (!reducedMotionRef.current) {
            const cycle = (now - blinkStartOffset) % 4000;
            if (cycle >= 3860) {
              const phase = (cycle - 3860) / 140;
              blinkWeight = Math.sin(phase * Math.PI);
            }
          }

          // Compute real-time mouth openness (0..1)
          const rawMouth = Math.max(
            0,
            Math.min(1, readMouthRef.current?.() ?? playbackRef.current?.mouth ?? 0)
          );
          smoothedMouth = reducedMotionRef.current
            ? rawMouth
            : smoothedMouth + (rawMouth - smoothedMouth) * Math.min(1, dt * 24 + 0.25);

          // Apply emotion expression morph targets
          for (const key of trackedEmotionKeys) {
            setMorphWeight(morphBindings, key, 0);
          }
          const emotionKey = (playbackRef.current?.emotion || "").trim().toLowerCase();
          const emotionWeights = EMOTION_MORPH_MAP[emotionKey];
          if (emotionWeights) {
            for (const [morphName, weight] of Object.entries(emotionWeights)) {
              let effective = weight;
              if (smoothedMouth > 0.08 && morphName.toLowerCase().includes("mouth")) {
                effective *= Math.max(0.2, 1 - smoothedMouth);
              }
              if (blinkWeight > 0.1 && morphName.toLowerCase().includes("eye")) {
                effective *= Math.max(0, 1 - blinkWeight);
              }
              setMorphWeight(morphBindings, morphName, effective);
            }
          }

          // Apply lip-sync & blink overrides last
          setMorphWeight(morphBindings, "EA_aa", smoothedMouth);
          setMorphWeight(morphBindings, "Fcl_MTH_A", smoothedMouth);
          setMorphWeight(morphBindings, "EA_blink", blinkWeight);
          setMorphWeight(morphBindings, "Fcl_EYE_Close", blinkWeight);

          renderer.render(scene, camera);
          rafId = requestAnimationFrame(renderFrame);
        };

        // Render initial frame synchronously so immediate snapshots have pixels
        renderer?.render(scene, camera);
        canvas.dataset.oc3dReady = "true";
        rafId = requestAnimationFrame(renderFrame);
      },
      undefined,
      () => {
        fail();
      }
    );

    return () => {
      canvas.removeEventListener("webglcontextlost", onContextLost);
      disposeResources();
    };
  }, [modelUrl]);

  return (
    <canvas
      ref={canvasRef}
      className={className}
      aria-label={characterName}
      data-oc-3d-avatar=""
      data-oc-variant={variant}
      data-oc-layout={layoutMode}
      style={{
        position: "absolute",
        inset: 0,
        width: "100%",
        height: "100%",
        display: "block",
        background: "transparent",
      }}
    />
  );
}
