// Write one JPEG image per PDF page. Offsets and stream lengths are byte counts.
export function scanPdf(pages) {
  const parts = [];
  const offsets = [0];
  const encoder = new TextEncoder();
  let length = 0;
  function append(part) {
    const bytes = typeof part === "string" ? encoder.encode(part) : part;
    parts.push(bytes);
    length += bytes instanceof Blob ? bytes.size : bytes.byteLength;
  }
  function object(id, ...contents) {
    offsets[id] = length;
    append(id + " 0 obj\n");
    contents.forEach(append);
    append("\nendobj\n");
  }

  append("%PDF-1.4\n");
  append(Uint8Array.of(37, 226, 227, 207, 211, 10));
  object(1, "<< /Type /Catalog /Pages 2 0 R >>");
  const kids = pages.map((_, index) => (3 * index + 3) + " 0 R").join(" ");
  object(2, `<< /Type /Pages /Count ${pages.length} /Kids [${kids}] >>`);
  for (const [index, {jpeg, width, height, turn}] of pages.entries()) {
    const page = index * 3 + 3;
    const [pageWidth, pageHeight] = width > height ? [842, 595] : [595, 842];
    const scale = Math.min(pageWidth / width, pageHeight / height);
    const drawWidth = width * scale;
    const drawHeight = height * scale;
    const x = (pageWidth - drawWidth) / 2;
    const y = (pageHeight - drawHeight) / 2;
    const commands = `q\n${drawWidth.toFixed(4)} 0 0 ${drawHeight.toFixed(4)} ${x.toFixed(4)} ${y.toFixed(4)} cm\n/Photo Do\nQ\n`;
    object(page, `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${pageWidth} ${pageHeight}] /Rotate ${turn} ` +
      `/Resources << /XObject << /Photo ${page + 1} 0 R >> >> /Contents ${page + 2} 0 R >>`);
    object(page + 1, `<< /Type /XObject /Subtype /Image /Width ${width} /Height ${height} ` +
      `/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${jpeg.size} >>\nstream\n`,
      jpeg, "\nendstream");
    object(page + 2, `<< /Length ${commands.length} >>\nstream\n${commands}endstream`);
  }

  const xref = length;
  append(`xref\n0 ${offsets.length}\n0000000000 65535 f \n`);
  for (const offset of offsets.slice(1)) append(String(offset).padStart(10, "0") + " 00000 n \n");
  append(`trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);
  return new Blob(parts, {type: "application/pdf"});
}
