import React from "react";
import { AbsoluteFill } from "remotion";
import { colorir, PropsCodigo } from "./Codigo";
import { CORES } from "./tipos";

// Thumbnail do vídeo longo de programação (1280x720): um pedaço do código à esquerda, com uma linha em
// destaque, e o título grande à direita. "capa" = 2 a 4 palavras; "capaLinha" = a linha que recebe o destaque.
export type PropsThumbCodigo = PropsCodigo & { capa?: string; capaLinha?: number };

const FONTE = "Consolas, 'Cascadia Mono', 'Courier New', monospace";

export const CodigoThumb: React.FC<PropsThumbCodigo> = ({ blocos, codigo = "", capa, tituloTela = "", marca = "", capaLinha }) => {
  const fonte = (blocos && blocos[0]?.codigo) || codigo;
  const linhas = fonte.split("\n").slice(0, 7);
  const destaque = capaLinha ? capaLinha - 1 : Math.min(1, linhas.length - 1);
  const palavras = (capa || tituloTela).toUpperCase().split(/\s+/).filter(Boolean);
  const meio = Math.ceil(palavras.length / 2);
  const tam = Math.max(...linhas.map((l) => l.length), 10);
  const fs = Math.min(30, 560 / (tam * 0.55));
  return (
    <AbsoluteFill style={{ background: "radial-gradient(circle at 30% 40%, #2A2F38 0%, #0E1015 70%)" }}>
      <div style={{ position: "absolute", left: 40, top: 150, width: 640, borderRadius: 20, background: "#1E2127",
        boxShadow: "0 30px 70px rgba(0,0,0,0.6)", overflow: "hidden", transform: "rotate(-2deg)" }}>
        <div style={{ height: 44, background: "#16181D", display: "flex", alignItems: "center", gap: 10, paddingLeft: 20 }}>
          {["#FF5F56", "#FFBD2E", "#27C93F"].map((c) => (
            <div key={c} style={{ width: 14, height: 14, borderRadius: 7, background: c }} />
          ))}
        </div>
        <div style={{ padding: "20px 24px" }}>
          {linhas.map((l, i) => (
            <div key={i} style={{ fontFamily: FONTE, fontSize: fs, lineHeight: 1.55, whiteSpace: "pre", borderRadius: 8,
              outline: i === destaque ? `3px solid ${CORES.destaque}` : "none", outlineOffset: 2,
              background: i === destaque ? "rgba(255,210,63,0.14)" : "transparent", opacity: i === destaque ? 1 : 0.55 }}>
              {colorir(l).map((tk, k) => <span key={k} style={{ color: tk.c }}>{tk.t}</span>)}
            </div>
          ))}
        </div>
      </div>
      <div style={{ position: "absolute", left: 720, right: 40, top: 0, bottom: 0, display: "flex", flexDirection: "column",
        justifyContent: "center", fontFamily: "'Arial Black', sans-serif", lineHeight: 1.02 }}>
        <div style={{ color: "#fff", fontSize: 92, WebkitTextStroke: "6px #111", paintOrder: "stroke fill" }}>
          {palavras.slice(0, meio).join(" ")}</div>
        <div style={{ color: CORES.destaque, fontSize: 92, WebkitTextStroke: "6px #111", paintOrder: "stroke fill" }}>
          {palavras.slice(meio).join(" ")}</div>
        {marca ? <div style={{ color: CORES.creme, opacity: 0.7, fontSize: 24, letterSpacing: 3, marginTop: 26 }}>{marca}</div> : null}
      </div>
    </AbsoluteFill>
  );
};
