// Defacing : suppression définitive des voxels du visage d'un scanner de la tête, avant tout enregistrement.
// Algorithme déterministe, sans modèle d'apprentissage ; il est décrit dans le README (section « Defacing ») et repris à
// l'identique par scripts/deface.py. Le volume (Int16, HU) et les fusions rééchantillonnées sur sa grille
// (Uint8) sont modifiés EN PLACE : les valeurs d'origine des voxels supprimés ne sont conservées nulle part.
// Repère du volume (voir DICOM.buildVolume) : x vers la gauche du patient, y vers l'arrière, z vers le haut.
(function(){
const P=Object.freeze({
  version:'1.0',
  bodyHU:-400,        // seuil peau / air (HU)
  headMinWidth:90,    // largeur gauche-droite d'une coupe de tête (mm), mesurée sur les 100 mm antérieurs
  headMaxWidth:250,
  noseDepth:15,       // nez : largeur < noseMaxWidth à 15 mm en arrière du point le plus antérieur…
  noseMaxWidth:45,
  cheekDepth:50,      // … et largeur ≥ headMinWidth à 50 mm en arrière (le visage derrière le nez)
  minNoseExtent:6,    // hauteur minimale (mm) des coupes répondant au critère du nez
  zoneAbove:55,       // zone supprimée : de 55 mm au-dessus de la pointe du nez…
  zoneBelow:80,       // … à 80 mm en dessous (menton compris)…
  cutDepth:30,        // … et en avant d'un plan coronal situé 30 mm en arrière de la pointe du nez
  margin:10,          // marge de protection autour des structures du dossier (mm)
  airHU:-1000,        // valeur écrite dans les voxels supprimés (air) ; 0 (« hors champ ») pour les fusions
  maxResidual:0.25,   // au-delà, alerte : les marges de protection gardent une part notable du visage
});
// structures qui décrivent la peau : non protégées, et retirées du dossier quand un visage est supprimé
const EXTERNAL=/^\s*(body|external|ext|outline|skin|peau|corps|patient|contour[\s_-]*(ext|externe|external)|bodys?[\s_-]*contour)\b/i;
const isExternal=name=>EXTERNAL.test(String(name||''));

// profil antérieur de chaque coupe axiale
function profiles(V){
  const {NX,NY,NZ,vol,spacing:[dx,dy]}=V, NXY=NX*NY, minRun=Math.max(3,Math.round(3/dx)), out=[];
  const rc=new Int32Array(NY);
  for(let z=0;z<NZ;z++){
    rc.fill(0); const base=z*NXY;
    for(let y=0;y<NY;y++){ const o=base+y*NX; let n=0; for(let x=0;x<NX;x++) if(vol[o+x]>P.bodyHU) n++; rc[y]=n; }
    let yf=-1; for(let y=0;y<NY;y++) if(rc[y]>=minRun){ yf=y; break; }
    if(yf<0){ out.push(null); continue; }
    const w=d=>{ const y=yf+Math.round(d/dy); return y<NY?rc[y]*dx:0; };
    let maxW=0; for(let y=yf, e=Math.min(NY,yf+Math.round(100/dy)); y<e; y++) if(rc[y]*dx>maxW) maxW=rc[y]*dx;
    const head=maxW>=P.headMinWidth&&maxW<=P.headMaxWidth;
    out.push({yf,head,maxW,nose:head&&w(P.noseDepth)<P.noseMaxWidth&&w(P.cheekDepth)>=P.headMinWidth});
  }
  return out;
}

// détection du visage : pointe du nez = coupe la plus antérieure parmi les coupes « nez » (au moins minNoseExtent mm)
function detect(V){
  const {NZ,NY,spacing:[,dy,dz]}=V, pr=profiles(V);
  const headMM=pr.filter(p=>p&&p.head).length*dz;
  let best=null;
  const noses=[]; for(let z=0;z<NZ;z++) if(pr[z]&&pr[z].nose) noses.push(z);
  // segments contigus de coupes « nez », on garde ceux d'au moins minNoseExtent mm
  const segs=[]; for(const z of noses){ const s=segs[segs.length-1]; if(s&&z===s[1]+1) s[1]=z; else segs.push([z,z]); }
  for(const [a,b] of segs){ if((b-a+1)*dz<P.minNoseExtent) continue;
    for(let z=a;z<=b;z++) if(!best||pr[z].yf<pr[best.z].yf) best={z}; }
  if(!best) return {face:false,headPresent:headMM>=30,headMM};
  const zN=best.z, yN=pr[zN].yf;
  const z0=Math.max(0,zN-Math.round(P.zoneBelow/dz)), z1=Math.min(NZ-1,zN+Math.round(P.zoneAbove/dz));
  const yCut=Math.min(NY,yN+Math.round(P.cutDepth/dy));
  return {face:true,headPresent:true,headMM,noseZ:zN,noseY:yN,z0,z1,yCut};
}

// dilatation 1D (distance de Tchebychev le long d'une ligne) : out[i]=1 si un voxel marqué est à ≤ r
function dilateLine(get,set,n,r){
  let last=-1e9; const tmp=new Uint8Array(n);
  for(let i=0;i<n;i++){ if(get(i)) last=i; if(i-last<=r) tmp[i]=1; }
  last=1e9; for(let i=n-1;i>=0;i--){ if(get(i)) last=i; if(last-i<=r) tmp[i]=1; }
  for(let i=0;i<n;i++) set(i,tmp[i]);
}

// masque de protection sur la boîte de la zone : structures du dossier (hors peau) dilatées de « margin » mm
function protection(V,rois,det){
  const {NX,NY,NZ,spacing:[dx,dy,dz]}=V, rx=Math.ceil(P.margin/dx), ry=Math.ceil(P.margin/dy), rz=Math.ceil(P.margin/dz);
  const bz0=Math.max(0,det.z0-rz), bz1=Math.min(NZ-1,det.z1+rz), BY=Math.min(NY,det.yCut+ry), BZ=bz1-bz0+1;
  const M=new Uint8Array(NX*BY*BZ), at=(x,y,z)=>((z-bz0)*BY+y)*NX+x, touched=[];
  for(const roi of rois){ if(isExternal(roi.name)) continue;
    const {sl}=DICOM.rasterize(roi,V); let any=false;
    for(let z=bz0;z<=bz1;z++){ const s=sl[z]; if(!s) continue;
      for(let j=0;j<s.h;j++){ const y=s.y0+j; if(y>=BY) break;
        for(let i=0;i<s.w;i++) if(s.m[j*s.w+i]){ M[at(s.x0+i,y,z)]=1; any=true; } } }
    if(any) touched.push(roi.name); }
  if(touched.length){
    for(let z=bz0;z<=bz1;z++) for(let y=0;y<BY;y++){ const o=at(0,y,z); dilateLine(i=>M[o+i],(i,v)=>{M[o+i]=v;},NX,rx); }
    for(let z=bz0;z<=bz1;z++) for(let x=0;x<NX;x++){ const o=at(x,0,z); dilateLine(i=>M[o+i*NX],(i,v)=>{M[o+i*NX]=v;},BY,ry); }
    const sz=NX*BY;
    for(let y=0;y<BY;y++) for(let x=0;x<NX;x++){ const o=at(x,y,bz0); dilateLine(i=>M[o+i*sz],(i,v)=>{M[o+i*sz]=v;},BZ,rz); }
  }
  return {has:(x,y,z)=>z>=bz0&&z<=bz1&&y<BY&&M[at(x,y,z)]===1,touched};
}

// Defacing complet. rois : structures chargées dans le dossier ; fusions : [{data:Uint8Array}] sur la grille du scanner.
// Retourne le compte rendu enregistré avec le dossier (traçabilité).
function run(V,rois,fusions=[]){
  const det=detect(V), {NX,NY,spacing:[dx,dy,dz]}=V, NXY=NX*NY;
  const rep={version:P.version,date:new Date().toISOString(),params:{...P},face:det.face,headPresent:det.headPresent,applied:false,
    removedVoxels:0,removedBodyVoxels:0,keptBodyVoxels:0,residual:0,protectedStructures:[],droppedStructures:[]};
  if(!det.face) return {rep,det};
  const prot=protection(V,rois,det), vol=V.vol;
  for(let z=det.z0;z<=det.z1;z++) for(let y=0;y<det.yCut;y++){ const o=z*NXY+y*NX;
    for(let x=0;x<NX;x++){ const k=o+x, body=vol[k]>P.bodyHU;
      if(prot.has(x,y,z)){ if(body) rep.keptBodyVoxels++; continue; }
      if(body) rep.removedBodyVoxels++;
      rep.removedVoxels++; vol[k]=P.airHU;
      for(const f of fusions) f.data[k]=0; } }
  const tot=rep.removedBodyVoxels+rep.keptBodyVoxels;
  rep.residual=tot?rep.keptBodyVoxels/tot:0;
  rep.applied=true;
  rep.protectedStructures=prot.touched;
  rep.droppedStructures=rois.filter(r=>isExternal(r.name)).map(r=>r.name);
  rep.zone={zMinMM:+(-P.zoneBelow).toFixed(0),zMaxMM:P.zoneAbove,slices:[det.z0,det.z1],cutDepthMM:P.cutDepth,
    heightMM:+((det.z1-det.z0+1)*dz).toFixed(1),depthMM:+(det.yCut*dy).toFixed(1),widthMM:+(NX*dx).toFixed(1)};
  rep.warning=rep.residual>P.maxResidual;
  return {rep,det};
}

// ---- vue de contrôle : rendus de surface (comme une reconstruction 3D) et coupe sagittale ----
// view : 'front' (face) ou 'side' (profil droit). Rendu ombré à partir de la carte de profondeur de la peau.
function renderSurface(V,canvas,view,zr){
  const {NX,NY,vol,spacing:[dx,dy,dz]}=V, NXY=NX*NY, [za,zb]=zr, H=zb-za+1;
  const W=view==='front'?NX:NY, du=view==='front'?dx:dy, D=new Float32Array(W*H).fill(NaN);
  for(let r=0;r<H;r++){ const z=zb-r, base=z*NXY;
    if(view==='front'){ for(let x=0;x<NX;x++) for(let y=0;y<NY;y++) if(vol[base+y*NX+x]>P.bodyHU){ D[r*W+x]=y*dy; break; } }
    else { for(let y=0;y<NY;y++){ const o=base+y*NX; for(let x=0;x<NX;x++) if(vol[o+x]>P.bodyHU){ D[r*W+(NY-1-y)]=x*dx; break; } } } }
  // la profondeur va vers +∞ en s'éloignant : la normale vient des différences finies
  const sc=dz/du, ch=Math.max(1,Math.round(H*sc));
  canvas.width=W; canvas.height=ch;
  const g=canvas.getContext('2d'), img=g.createImageData(W,ch), L=[0,-0.45,0.89];
  for(let rr=0;rr<ch;rr++){ const r=Math.min(H-1,Math.floor(rr/sc));
    for(let u=0;u<W;u++){ const d=D[r*W+u], p=(rr*W+u)*4; img.data[p+3]=255;
      if(Number.isNaN(d)){ img.data[p]=img.data[p+1]=img.data[p+2]=18; continue; }
      const dl=D[r*W+Math.max(0,u-1)], dr=D[r*W+Math.min(W-1,u+1)], du2=D[Math.max(0,r-1)*W+u], dd=D[Math.min(H-1,r+1)*W+u];
      const gx=(Number.isNaN(dr)||Number.isNaN(dl))?0:(dr-dl)/(2*du), gz=(Number.isNaN(du2)||Number.isNaN(dd))?0:(dd-du2)/(2*dz);
      const n=[-gx,-gz,-1], nn=Math.hypot(...n), lam=Math.max(0,-(n[0]*L[0]+n[1]*L[1]+n[2]*L[2])/nn);
      const v=Math.round(40+200*lam); img.data[p]=v; img.data[p+1]=v*0.92; img.data[p+2]=v*0.85; } }
  g.putImageData(img,0,0);
}
function renderSagittal(V,canvas,x,zr){
  const {NX,NY,vol,spacing:[,dy,dz]}=V, NXY=NX*NY, [za,zb]=zr, H=zb-za+1, sc=dz/dy, ch=Math.max(1,Math.round(H*sc));
  canvas.width=NY; canvas.height=ch;
  const g=canvas.getContext('2d'), img=g.createImageData(NY,ch);
  for(let rr=0;rr<ch;rr++){ const z=zb-Math.min(H-1,Math.floor(rr/sc));
    for(let y=0;y<NY;y++){ const hu=vol[z*NXY+y*NX+x], v=Math.max(0,Math.min(255,Math.round((hu+160)/400*255))), p=(rr*NY+y)*4;
      img.data[p]=img.data[p+1]=img.data[p+2]=v; img.data[p+3]=255; } }
  g.putImageData(img,0,0);
}
// plage de coupes montrée dans la vue de contrôle : la tête (zone supprimée et au-dessus), sinon tout le volume
function controlRange(V,det){
  if(det&&det.face) return [Math.max(0,det.z0-Math.round(40/V.spacing[2])),V.NZ-1];
  return [0,V.NZ-1];
}

window.Deface={PARAMS:P,isExternal,detect,run,renderSurface,renderSagittal,controlRange};
})();
