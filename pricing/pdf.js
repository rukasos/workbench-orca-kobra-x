// Offline static subsets. Include font licenses in the single-file plugin.
const fontLicenses=__LICENSES__
const faces=__FONTS__
let fontTask
function loadFonts(){
  return fontTask??=Promise.all(faces.map(async f=>{
    const face=new FontFace(f.name,Uint8Array.from(atob(f.data),ch=>ch.charCodeAt(0)))
    document.fonts.add(await face.load())
  }))
}
function vectorPdf(background,runs){
  const objects=[null,'<< /Type /Catalog /Pages 2 0 R >>','<< /Type /Pages /Kids [3 0 R] /Count 1 >>',null]
  const add=obj=>objects.push(obj)-1
  const stream=(bytes,attrs='')=>add('<< '+attrs+' /Length '+bytes.length+' >>\nstream\n'+bytes+'\nendstream')
  const hex=n=>n.toString(16).padStart(4,'0')
  const ref=n=>n+' 0 R'
  const jpg=atob(background.toDataURL('image/jpeg',.96).split(',')[1])
  const bg=stream(jpg,'/Type /XObject /Subtype /Image /Width '+background.width+' /Height '+background.height+' /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode')
  let content='q 595 0 0 842 0 0 cm /Bg Do Q\n',resources=''
  const used=faces.map(()=>new Map())
  for(const {face,size,x,y,color,value} of runs){
    let codes=''
    for(const ch of value){
      const [gid,width]=faces[face].glyph[ch]
      used[face].set(gid,[ch.codePointAt(0),width])
      codes+=hex(gid)
    }
    const rgb=color.slice(1).match(/../g).map(v=>(parseInt(v,16)/255).toFixed(4)).join(' ')
    content+='BT '+rgb+' rg /F'+face+' '+(size*595/1240).toFixed(3)+' Tf '+(x*595/1240).toFixed(3)+' '+(842-y*842/1754).toFixed(3)+' Td <'+codes+'> Tj ET\n'
  }
  used.forEach((map,i)=>{
    if(!map.size)return
    const f=faces[i],name='/'+f.name,bytes=atob(f.data)
    const file=stream(bytes,'/Length1 '+bytes.length)
    const desc=add('<< /Type /FontDescriptor /FontName '+name+' /Flags 32 /FontBBox ['+f.bbox.join(' ')+'] /ItalicAngle 0 /Ascent '+f.asc+' /Descent '+f.desc+' /CapHeight '+f.cap+' /StemV 90 /FontFile2 '+ref(file)+' >>')
    const entries=[...map].sort((a,b)=>a[0]-b[0])
    const widths=entries.map(([gid,[,w]])=>gid+' ['+w+']').join(' ')
    const sys='<< /Registry (Adobe) /Ordering (Identity) /Supplement 0 >>'
    const cid=add('<< /Type /Font /Subtype /CIDFontType2 /BaseFont '+name+' /CIDSystemInfo '+sys+' /FontDescriptor '+ref(desc)+' /CIDToGIDMap /Identity /W ['+widths+'] >>')
    let cmap='/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n/CMapName /WBUnicode def\n/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n'
    for(let k=0;k<entries.length;k+=100){
      const group=entries.slice(k,k+100)
      cmap+=group.length+' beginbfchar\n'+group.map(([gid,[u]])=>'<'+hex(gid)+'> <'+hex(u)+'>').join('\n')+'\nendbfchar\n'
    }
    const unicode=stream(cmap+'endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend')
    const font=add('<< /Type /Font /Subtype /Type0 /BaseFont '+name+' /Encoding /Identity-H /DescendantFonts ['+ref(cid)+'] /ToUnicode '+ref(unicode)+' >>')
    resources+=' /F'+i+' '+ref(font)
  })
  objects[3]='<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font <<'+resources+' >> /XObject << /Bg '+ref(bg)+' >> >> /Contents '+ref(stream(content))+' >>'
  let pdf='%PDF-1.4\n',xref='xref\n0 '+objects.length+'\n0000000000 65535 f \n'
  objects.forEach((obj,i)=>{if(i){xref+=String(pdf.length).padStart(10,'0')+' 00000 n \n';pdf+=i+' 0 obj\n'+obj+'\nendobj\n'}})
  return btoa(pdf+xref+'trailer\n<< /Size '+objects.length+' /Root 1 0 R >>\nstartxref\n'+pdf.length+'\n%%EOF')
}
