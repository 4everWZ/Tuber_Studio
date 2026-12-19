import * as T from "three";
import { RoundedBoxGeometry } from "three/examples/jsm/geometries/RoundedBoxGeometry.js";
import type { Room, Scene } from "./types";

type Setting = Scene["setting"];
const walnut = 0x81492e, honey = 0xc68651, oak = 0xe5ad70, pale = 0xffedc7;
const blue = 0x3c7481, sage = 0x8bb5a6, clay = 0xcc6949, brass = 0xe0a557;
const pi = Math.PI;

// A repeatable grain shared by the timber, and a much finer weave for the soft furnishings.
function finish(fabric: boolean) {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 512;
  const c = canvas.getContext("2d")!;
  c.fillStyle = "#fbf9f6";
  c.fillRect(0,0,512,512);
  if (fabric) {
    c.fillStyle = "#8e736029";
    for (let i=0;i<512;i+=4) {
      c.fillRect(i,0,1,512);
      c.fillRect(0,i,512,1);
    }
  } else {
    for (let j=-16;j<530;j+=2) {
      const start = j*97 % 74;
      c.strokeStyle = j%14 ? "#7c452314" : "#67311922";
      c.lineWidth = j%10 ? 1 : 2;
      c.beginPath();
      for(let i=start;i<=526;i+=8) {
        const phase = j*.062+Math.sin(i*.021+j*.11);
        const knot = Math.exp(-(((i-322)**2)/1400+((j-130)**2)/950));
        c.lineTo(i,j+5*Math.sin(i*.017+phase)+2*Math.cos(i*.042+j*.07)+22*knot*Math.sign(j-130));
      }
      c.stroke();
    }
  }
  const map = new T.CanvasTexture(canvas);
  map.colorSpace = T.SRGBColorSpace;
  map.anisotropy = 4;
  return map;
}

function shadowMaterial() {
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 128;
  const c = canvas.getContext("2d")!;
  const gradient = c.createRadialGradient(64,64,0,64,64,64);
  gradient.addColorStop(0,"#251529b0");
  gradient.addColorStop(.52,"#25152950");
  gradient.addColorStop(1,"#25152900");
  c.fillStyle=gradient;
  c.fillRect(0,0,128,128);
  return new T.MeshBasicMaterial({map:new T.CanvasTexture(canvas),transparent:true,depthWrite:false});
}

function scenery({period, weather}: Setting) {
  const canvas = document.createElement("canvas");
  canvas.width = 1024;
  canvas.height = 640;
  const c = canvas.getContext("2d")!;
  const night = period === "night";
  const gradient = c.createLinearGradient(0, 0, 0, 540);
  gradient.addColorStop(0, night ? "#122447" : period === "day" ? "#54b6eb" : "#82629e");
  gradient.addColorStop(1, night ? "#778ec6" : period === "day" ? "#fff4cd" : "#ffbb82");
  c.fillStyle = gradient;
  c.fillRect(0, 0, 1024, 640);
  function dot(x: number, y: number, r: number) {
    c.beginPath(); c.arc(x, y, r, 0, 2 * pi); c.fill();
  }
  c.fillStyle = "#fff6c8";
  dot(614, 146, 60);
  if (night) {
    for (let i = 0; i < 90; i++) dot((i * 217) % 1024, i * i % 403, 1 + i % 3);
  } else {
    c.fillStyle = "#ffffff83";
    for (let i = 0; i < 16; i++) dot(100 + i * 23, 175 + Math.sin(i) * 14, 34 + i % 4 * 7);
  }
  for (let j = 0; j < 4; j++) {
    c.fillStyle = (night ? ["#4d6897","#334976","#273e66","#192b4c"] :
      ["#8abbc4","#66989e","#457f89","#2d6373"])[j];
    c.beginPath(); c.moveTo(0, 640);
    for (let x = 0; x <= 1024; x += 8) {
      c.lineTo(x, 355 + 68 * j + 49 * Math.sin(x / 141 + j * 3) + 27 * Math.cos(x / 83 + j * 6));
    }
    c.lineTo(1024, 640); c.fill();
  }
  if (weather !== "clear") {
    c.fillStyle = "#ffffffaa";
    for (let i = 0; i < 230; i++) {
      const x = (i * 117) % 1024, y = (i * 557) % 640;
      if (weather === "snow") dot(x, y, 2 + i % 4);
      else c.fillRect(x, y, 2, 23);
    }
  }
  const map = new T.CanvasTexture(canvas);
  map.colorSpace = T.SRGBColorSpace;
  return map;
}

// Reuse primitive geometry, fabric colours and timber finishes throughout one room.
export class Attic {
  scene = new T.Scene();
  private materials = new Map<number, T.MeshStandardMaterial>();
  private timber = finish(false);
  private textile = finish(true);
  private shade = shadowMaterial();
  private plane = new T.PlaneGeometry();
  private cube = new T.BoxGeometry();
  private sphere = new T.SphereGeometry(1, 20, 14);
  private cylinders = new Map<number, T.CylinderGeometry>();
  private rounded = new Map<string, T.BufferGeometry>();
  private sky = new T.MeshBasicMaterial();
  private skyKey = "";
  private sun = new T.DirectionalLight(0xffedbe, 1.7);
  private ambient = new T.HemisphereLight(0xfff5e0, 0xc19779, 1.95);
  private party = new T.Group();
  private objects = new Map<string, T.Group>();
  private warm = new T.MeshBasicMaterial({color: 0xffefb7});
  private neon = new T.MeshBasicMaterial({color: 0xa5d6da});


  constructor() {
    this.scene.background = new T.Color(0x393046);
    this.sun.position.set(-3, 6, 4);
    this.sun.castShadow = true;
    Object.assign(this.sun.shadow.camera, {left: -5, right: 5, top: 5, bottom: -5, near: .1, far: 16});
    this.sun.shadow.camera.updateProjectionMatrix();
    this.sun.shadow.mapSize.set(1024, 1024);
    this.sun.shadow.normalBias = .018;
    this.sun.shadow.bias = -.00025;
    this.scene.add(this.sun, this.ambient, this.party);
    this.shell();
    this.bed();
    this.desk();
    this.details();
  }

  private mesh(parent: T.Object3D, geo: T.BufferGeometry, mat: number | T.Material,
    x: number, y: number, z: number, w = 1, h = 1, d = 1) {
    if (typeof mat === "number") {
      if (!this.materials.has(mat)) {
        const metal = mat === brass;
        const map = [oak, walnut, honey, 0xc68150, 0xd4905d, 0xd09665, 0xcb875d].includes(mat)
          ? this.timber : [blue,sage,clay,pale,0xdd8054,0xfff3dc].includes(mat) ? this.textile : null;
        this.materials.set(mat, new T.MeshStandardMaterial({
          color: mat, map, roughness:metal ? .33 : .79, metalness:metal ? .24 : 0,
        }));
      }
      mat = this.materials.get(mat)!;
    }
    const obj = new T.Mesh(geo, mat);
    obj.scale.set(w, h, d);
    obj.position.set(x,y,z);
    obj.castShadow = obj.receiveShadow = !(mat instanceof T.MeshBasicMaterial);
    parent.add(obj);
    return obj;
  }

  private shadow(p: T.Object3D, x:number, y:number, z:number, w:number, d:number) {
    const mesh = this.mesh(p,this.plane,this.shade,x,y,z,w,d);
    mesh.rotation.x = -pi/2;
    mesh.raycast = () => {};
  }

  private box(p: T.Object3D, mat: number | T.Material, x: number, y: number, z: number,
    w: number, h: number, d: number, radius = 0) {
    if (!radius) return this.mesh(p, this.cube, mat, x,y,z,w,h,d);
    const key = [w,h,d,radius].join();
    if (!this.rounded.has(key)) this.rounded.set(key, new RoundedBoxGeometry(w,h,d,2,radius));
    return this.mesh(p, this.rounded.get(key)!, mat, x,y,z);
  }

  private cyl(p: T.Object3D, mat: number | T.Material, x: number, y: number, z: number,
    r: number, height: number, taper = 1) {
    if (!this.cylinders.has(taper)) this.cylinders.set(taper, new T.CylinderGeometry(taper,1,1,36));
    return this.mesh(p, this.cylinders.get(taper)!, mat, x,y,z,r,height,r);
  }

  private shell() {
    const p = this.scene;
    const wood = [0xc68150, 0xd4905d, 0xd09665, 0xcb875d];
    this.box(p, walnut, 0,-.16,0,6.6,.24,5.1,.08);
    for (let i = 0; i < 18; i++) {
      const split = ((i * 19) % 13 - 6) * .31;
      const z = -2.38 + i * .28;
      this.box(p,wood[i%4],(split-3.22)/2,-.04,z,3.21+split,.08,.276);
      this.box(p,wood[(i+1)%4],(split+3.22)/2,-.04,z,3.21-split,.08,.276);
    }
    this.box(p,0xe7b78c,0,1.2,-2.46,6.4,2.4,.14);
    const triangle = new T.Shape();
    triangle.moveTo(-3.2,2.4); triangle.lineTo(0,3.93); triangle.lineTo(3.2,2.4);
    this.mesh(p,new T.ShapeGeometry(triangle),0xe7b78c,0,0,-2.46).castShadow = false;
    for (const side of [-1,1]) {
      this.box(p,0xe2af82,side * 3.2,1.17,-.94,.14,2.34,3.1).castShadow = false;
      this.box(p,walnut,side * 3.11,1.18,.62,.16,2.36,.17);
      this.box(p,walnut,side * 3.08,.12,-.92,.12,.24,3.15);
      this.box(p,walnut,side * 3.06,1.18,-2.28,.18,2.35,.18);
      for (const z of [-2.29,-1.1,.6]) {
        this.box(p,walnut,side * 1.57,3.12,z,3.61,.18,.21,.022).rotation.z = -side*.447;
      }
      for (let j=0;j<8;j++) {
        this.box(p,wood[j%4],side*1.61,3.25,-2.41+j*.405,3.58,.075,.398).rotation.z = -side*.447;
      }
    }
    this.box(p,walnut,0,3.84,-.93,.18,.24,3.32);
    this.box(p,walnut,0,.11,-2.29,6.16,.22,.11);
    this.shadow(p,-1.91,.004,-1.02,2.8,2.15);
    this.shadow(p,2.18,.004,-.68,2.7,3.32);
    this.shadow(p,-2.45,.004,.51,1.43,1.31);
    this.box(p,walnut,0,1.74,-2.32,2.66,1.64,.16,.04);
    this.box(p,this.sky,0,1.75,-2.23,2.46,1.44,.02);
    for (const x of [-.41,.41]) this.box(p,oak,x,1.75,-2.19,.053,1.48,.08);
    this.box(p,oak,0,1.94,-2.18,2.5,.054,.08);
    this.box(p,oak,0,1,-2.12,2.85,.1,.53,.028);
    this.box(p,brass,0,2.66,-2.05,3.09,.05,.05);
    for (const side of [-1,1]) {
      for (let i=0;i<4;i++) {
        this.cyl(p,i%2?0x729b95:0x8ab3a2,side*(1.18+i*.094),1.78,-2.05,.079,1.73,.8);
      }
      this.box(p,brass,side*1.32,1.47,-1.955,.42,.08,.08,.03);
    }
    for (let i=-7;i<=7;i++) {
      const y=2.74+.45*(i/7)**2;
      this.mesh(p,this.sphere,this.warm,i*.31,y,-1.96,.041,.041,.041);
      this.box(p,walnut,i*.31,y+.061,-1.96,.32,.015,.015).rotation.z=.058*i;
      this.mesh(this.party,this.sphere,i%2 ? clay : sage,i*.31,y-.108,-1.96,.072,.072,.072);
    }
    for (const side of [-1,1]) {
      const glow = new T.PointLight(0xffb35a, .45, 1.65);
      glow.position.set(side*1.86,2.91,-1.94);
      p.add(glow);
    }
  }

  private bed() {
    const p = this.scene;
    this.box(p,walnut,2.35,.31,-.87,1.38,.36,2.55,.05);
    this.box(p,honey,2.35,.64,-2.1,1.43,.99,.16,.08);
    this.box(p,pale,2.35,.55,-.85,1.34,.27,2.32,.11);
    for (const x of [2.05,2.65]) this.box(p,0xfff3dc,x,.77,-1.68,.56,.23,.54,.11).rotation.x=.26;
    this.box(p,blue,2.35,.705,-.44,1.41,.23,1.66,.106);
    this.box(p,sage,2.35,.81,-1.09,1.41,.16,.38,.078);
    for (let j=0;j<3;j++) for (let i=0;i<5;i++) {
      this.box(p,sage,1.86+.245*i,.823,-.75+j*.29,.044,.007,.044).rotation.y=pi/4;
    }
    for (let i=0;i<3;i++) this.box(p,pale,2.35,.821,.06+i*.08,1.27,.01,.025);
    this.box(p,honey,1.22,.34,-1.75,.66,.66,.64,.036);
    for (const y of [.21,.5]) {
      this.box(p,oak,1.22,y,-1.415,.55,.245,.04,.019);
      this.mesh(p,this.sphere,brass,1.22,y,-1.36,.048,.048,.042);
    }
    this.box(p,walnut,2.3,1.78,-2.3,.85,.94,.08);
    this.box(p,pale,2.3,1.78,-2.25,.76,.85,.03);
    this.mesh(p,this.sphere,clay,2.3,1.9,-2.225,.22,.22,.012);
    for(let i=0;i<3;i++) this.box(p,blue,2.3,1.67-.068*i,-2.216,.58,.03,.01);
  }

  private desk() {
    const p = this.scene;
    this.box(p,oak,-1.84,.72,-1.36,1.98,.12,.82,.034);
    for (const x of [-2.65,-1.04]) for(const z of [-1.65,-1.1]) this.box(p,walnut,x,.34,z,.105,.68,.1,.018);
    this.box(p,0x3e4143,-2.05,1.22,-1.52,.78,.53,.065,.025);
    this.box(p,this.neon,-2.05,1.22,-1.483,.704,.436,.01);
    for (let i=0;i<5;i++) {
      const w = .15+Math.sin(i*2)*.08;
      this.box(p,blue,-2.32+w/2,1.35-i*.049,-1.475,w,.013,.009);
    }
    this.mesh(p,this.sphere,this.warm,-1.87,1.24,-1.47,.086,.086,.012);
    this.box(p,0x575252,-2.05,.91,-1.52,.085,.26,.08);
    this.box(p,0xe2d3bf,-2.05,.808,-1.17,.58,.048,.18,.02);
    for (let i=0;i<9;i++) this.box(p,pale,-2.28+.058*i,.834,-1.17,.052,.009,.14);
    this.shadow(p,-2.06,.782,-1.34,1,.52);
    this.shadow(p,-1.95,.006,-.51,.91,.93);
    for (const x of [-2.19,-1.71]) for(const z of [-.81,-.37]) this.box(p,walnut,x,.25,z,.061,.5,.055);
    this.box(p,clay,-1.95,.5,-.6,.63,.14,.58,.057);
    for (const x of [-2.18,-1.72]) this.box(p,honey,x,.78,-.34,.068,.62,.068);
    this.box(p,clay,-1.95,1,-.34,.62,.27,.107,.05).rotation.x=.1;
    this.box(p,honey,-2.61,.466,.42,.77,.91,.62,.026);
    this.box(p,walnut,-2.61,.47,.74,.68,.73,.03);
    this.box(p,oak,-2.61,.46,.76,.74,.05,.09);
    for (let j=0;j<2;j++) for (let i=0;i<7;i++) {
      const h=.19 + ((i*7+j)%5)*.028;
      this.box(p,[clay,pale,blue,brass,sage][(i+j)%5],-2.887+i*.09,.12+.38*j+h/2,.77,.082,h,.07);
    }
  }

  private details() {
    const p = this.scene;
    for (const [radius, color, y] of [[1.24,clay,.012],[1.16,pale,.021],[1.1,clay,.03],[.93,0xdd8054,.04]]) {
      this.cyl(p,color,.1,y,.74,radius,.014).scale.z *= .77;
    }
    for (let i=0; i<32; i++) {
      const a = i*pi/16;
      this.box(p,pale,.1+1.01*Math.cos(a),.041,.74+.78*Math.sin(a),.04,.008,.04).rotation.y=a;
    }
    this.shadow(p,.14,.05,.78,1.69,1.48);
    for (let i=0; i<3; i++) {
      const a = i*2*pi/3;
      this.cyl(p,walnut,.14+.34*Math.cos(a),.21,.78+.34*Math.sin(a),.053,.35);
    }
    this.cyl(p,oak,.14,.39,.78,.56,.08);
    this.cyl(p,walnut,.14,.352,.78,.525,.023);
    const lamp = new T.PointLight(0xffc57c,4.55,6);
    lamp.position.set(-1.62,2.26,.01);
    this.scene.add(lamp);
    this.cyl(p,walnut,-1.62,2.82,0,.015,.55);
    this.cyl(p,this.warm,-1.62,2.46,0,.32,.31,.46);
    this.cyl(p,brass,-1.62,2.65,0,.098,.082);
    for (let i=0;i<6;i++) {
      const x = -2.75+i*.164;
      this.box(p,[blue,clay,sage,pale][i%4],x,2.01+Math.sin(i*2)*.04,-2.3,.124,.285,.055);
    }
    this.box(p,honey,-2.31,1.805,-2.26,1.24,.078,.23);
  }

  private build(item: Scene["items"][number]) {
    const p = new T.Group();
    p.userData.item = item.id;
    this.shadow(p,0,.003,0,.49,.36);
    if (item.asset === "lamp") {
      this.cyl(p,walnut,0,.026,0,.128,.052);
      this.cyl(p,brass,0,.188,0,.022,.31);
      this.cyl(p,brass,0,.306,0,.065,.046);
      this.cyl(p,brass,0,.06,0,.089,.021,.64);
      this.cyl(p,brass,.073,.246,0,.003,.14);
      this.mesh(p,this.sphere,brass,.073,.174,0,.012,.016,.012);
      this.cyl(p,item.lit ? this.warm : 0xd09d78,0,.402,0,.17,.192,.64);
      for(let i=0;i<24;i++) {
        const a=i*pi/12;
        const trim=this.cyl(p,0xd09548,.1395*Math.cos(a),.402,.1395*Math.sin(a),.002,.198);
        trim.rotation.order="YZX";
        trim.rotation.y=-a;
        trim.rotation.z=.31;
      }
      this.cyl(p,brass,0,.502,0,.113,.016);
      this.cyl(p,brass,0,.307,0,.171,.014);
      if (item.lit) {
        const bulb = new T.PointLight(0xffbd70,1.28,2.3);
        bulb.position.set(0,.28,.02);
        p.add(bulb);
      }
    } else if (item.asset === "plant") {
      this.cyl(p,clay,0,.09,0,.094,.18,1.3);
      this.cyl(p,pale,0,.16,0,.129,.028);
      for (let i=0;i<8;i++) {
        const a=i*2.4;
        this.mesh(p,this.sphere,i%2 ? 0x63916c : 0x487557,
          Math.cos(a)*.081,.24+i*.016,Math.sin(a)*.079,.055,.09,.049).rotation.z=Math.sin(a);
      }
    } else if (item.asset === "radio") {
      this.box(p,walnut,0,.125,0,.44,.25,.22,.032);
      this.box(p,honey,0,.125,.106,.401,.208,.022,.01);
      for(let i=0;i<9;i++) this.box(p,walnut,-.169+i*.022,.125,.12,.011,.164,.012);
      for (const y of [.085,.167]) this.cyl(p,brass,.108,y,.132,.034,.04).rotation.x=pi/2;
    } else if (item.asset === "mug") {
      this.cyl(p,blue,0,.073,0,.065,.146);
      this.cyl(p,walnut,0,.147,0,.054,.003);
      this.mesh(p,this.sphere,blue,.069,.075,0,.049,.05,.024);
    }
    this.scene.add(p);
    return p;
  }

  sync(scene: Scene | Room) {
    const {setting} = scene;
    const key = JSON.stringify(setting);
    if (this.skyKey !== key) {
      this.skyKey = key;
      this.sky.map?.dispose();
      this.sky.map = scenery(setting);
      this.sky.needsUpdate = true;
      this.party.visible = Boolean(setting.holiday);
      const night = setting.period === "night";
      this.ambient.intensity = night ? 1.25 : 2.08;
      this.ambient.color.set(night ? 0x9ebaff : 0xfff2e1);
      this.sun.intensity = night ? .67 : 1.78;
      this.sun.color.set(night ? 0x9bb9f7 : setting.period === "day" ? 0xfff6dc : 0xffb863);
    }
    const keep = new Set<string>();
    for (const item of scene.items) {
      const socket = scene.sockets.find(s => s.id === item.slot);
      if (!socket || !scene.assets.some(a => a.id === item.asset && a.compatibility === "attic-v1")) continue;
      const key = JSON.stringify([item.id,item.asset,item.lit]);
      const obj = this.objects.get(key) ?? this.build(item);
      obj.position.set(...socket.position);
      obj.rotation.y = item.turn * pi / 180;
      this.objects.set(key, obj);
      keep.add(key);
    }
    for (const [key, obj] of this.objects) if (!keep.has(key)) {
      this.scene.remove(obj);
      this.objects.delete(key);
    }
  }

  dispose() {
    const geometries = new Set<T.BufferGeometry>([...this.rounded.values(), ...this.cylinders.values(), this.plane]);
    this.scene.traverse(obj => { if (obj instanceof T.Mesh) geometries.add(obj.geometry); });
    for (const geometry of geometries) geometry.dispose();
    this.timber.dispose();
    this.textile.dispose();
    this.shade.map?.dispose();
    this.shade.dispose();
    for (const material of [...this.materials.values(),this.warm,this.neon,this.sky]) material.dispose();
    this.sky.map?.dispose();
    this.sun.shadow.dispose();
    this.scene.clear();
  }
}
