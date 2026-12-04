import React, { useMemo } from "react";
import {
  AbsoluteFill,
  Audio,
  interpolate,
  spring,
  staticFile,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";
import { Legendas } from "./Legendas";
import { Efeitos, MusicaDeFundo } from "./Som";
import { CORES, Efeito, Palavra } from "./tipos";

// Vídeo de programação: um editor de código na tela, o código sendo digitado, zoom e destaque
// no trecho que a narração explica, pergunta para quem assiste, rótulo, saída do terminal.

export type Passo = {
  tipo: "digitar" | "foco" | "pergunta" | "rotulo" | "saida" | "geral" | "fim";
  inicio: number; // segundos
  duracao: number; // segundos
  linha?: number; // 1 = primeira linha
  trecho?: string; // texto da linha que recebe o destaque
  texto?: string;
  linhas?: string[];
};

export type PropsCodigo = {
  duracaoSegundos: number;
  narracao: string;
  musica?: string | null;
  palavras: Palavra[];
  codigo: string;
  linguagem?: string;
  arquivo?: string;
  tituloTela?: string;
  marca?: string;
  passos: Passo[];
  efeitos?: Efeito[];
};

export const exemploCodigo: PropsCodigo = {
  duracaoSegundos: 8,
  narracao: "",
  palavras: [],
  codigo: 'for (int i = 0; i < 5; i++) {\n    System.out.println(i);\n}',
  arquivo: "Exemplo.java",
  tituloTela: "JAVA",
  passos: [
    { tipo: "digitar", inicio: 0, duracao: 2 },
    { tipo: "foco", inicio: 3, duracao: 5, linha: 1, trecho: "i++" },
  ],
};

// ---------------------------------------------------------------- cores de sintaxe (tema escuro)
const COR = {
  fundo: "#1E2127",
  barra: "#16181D",
  texto: "#ABB2BF",
  palavra: "#C678DD",
  tipo: "#E5C07B",
  texto_str: "#98C379",
  numero: "#D19A66",
  metodo: "#61AFEF",
  comentario: "#7F848E",
  gutter: "#4B5263",
};
const PALAVRAS = new Set(
  ("abstract boolean break byte case catch char class const continue default do double else enum extends final " +
    "finally float for if implements import instanceof int interface long new package private protected public " +
    "return short static super switch this throw throws try void while var let function def elif in not and or " +
    "true false null None True False print lambda from as with pass yield async await").split(" "),
);

type Token = { t: string; c: string };
function colorir(linha: string): Token[] {
  const re = /(\/\/.*$|#.*$)|("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(\b\d+(?:\.\d+)?\b)|([A-Za-z_]\w*)|(\s+)|(.)/g;
  const out: Token[] = [];
  let m: RegExpExecArray | null;
  while ((m = re.exec(linha))) {
    const [tudo, coment, str, num, nome] = m;
    let c = COR.texto;
    if (coment) c = COR.comentario;
    else if (str) c = COR.texto_str;
    else if (num) c = COR.numero;
    else if (nome) {
      const depois = linha.slice(m.index + tudo.length);
      if (PALAVRAS.has(nome)) c = COR.palavra;
      else if (/^[A-Z]/.test(nome)) c = COR.tipo;
      else if (/^\s*\(/.test(depois)) c = COR.metodo;
    }
    out.push({ t: tudo, c });
  }
  return out;
}

// ---------------------------------------------------------------- medidas
const FONTE_CODIGO = "Consolas, 'Cascadia Mono', 'Courier New', monospace";
const BARRA = 64;
const ED_X = 40;
const ED_Y = 330;
const ED_W = 1000;

// A fonte diminui para a linha mais comprida caber (até 26 px); a janela tem a altura do código.
function medidas(linhas: string[]) {
  const maior = Math.max(1, ...linhas.map((l) => l.length));
  const ESQ = 96; // onde o código começa (depois dos números de linha)
  const FS = Math.max(26, Math.min(40, (ED_W - ESQ - 40) / (maior * 0.55)));
  const LH = FS * 1.6;
  const TOPO = 34;
  const h = Math.min(900, Math.max(420, BARRA + TOPO * 2 + linhas.length * LH));
  return { FS, LH, CW: FS * 0.55, ESQ, TOPO, ED: { x: ED_X, y: ED_Y, w: ED_W, h } };
}

// o comando que aparece no terminal, como se a pessoa rodasse o programa
function comandoRodar(linguagem: string, arquivo: string) {
  const nome = arquivo.replace(/\.[^.]+$/, "");
  if (linguagem === "python") return `python ${arquivo}`;
  if (linguagem === "javascript") return `node ${arquivo}`;
  if (linguagem === "csharp") return "dotnet run";
  if (linguagem === "c") return `./${nome}`;
  if (linguagem === "java") return `java ${nome}`;
  return `rodar ${arquivo}`;
}

const ativo = (p: Passo, t: number) => t >= p.inicio && t < p.inicio + p.duracao;

export const Codigo: React.FC<PropsCodigo> = ({
  narracao,
  musica,
  palavras,
  codigo,
  arquivo = "Main.java",
  linguagem = "java",
  tituloTela = "",
  marca = "",
  passos,
  efeitos = [],
}) => {
  const frame = useCurrentFrame();
  const { fps, durationInFrames } = useVideoConfig();
  const t = frame / fps;
  const linhas = useMemo(() => codigo.split("\n"), [codigo]);
  const cores = useMemo(() => linhas.map(colorir), [linhas]);
  const { FS, LH, CW, ESQ, TOPO, ED } = useMemo(() => medidas(linhas), [linhas]);
  const abaixo = ED.y + ED.h + 40; // onde ficam a pergunta, o terminal e o cartão final

  // ---- digitação: o recuo aparece de uma vez; só o texto é "digitado"
  const digitar = passos.find((p) => p.tipo === "digitar");
  const tamanhos = linhas.map((l) => l.trimStart().length);
  const total = tamanhos.reduce((a, b) => a + b, 0);
  const visiveis = digitar
    ? Math.floor(interpolate(t, [digitar.inicio, digitar.inicio + Math.max(0.5, digitar.duracao * 0.85)], [0, total], {
        extrapolateLeft: "clamp",
        extrapolateRight: "clamp",
      }))
    : total;
  let resta = visiveis;
  const mostrar = linhas.map((l, i) => {
    const recuo = l.length - tamanhos[i];
    const n = Math.max(0, Math.min(tamanhos[i], resta));
    resta -= n;
    return n > 0 || (i === 0 && visiveis === 0) ? recuo + n : 0;
  });
  const digitando = visiveis < total;
  const linhaCursor = digitando ? mostrar.findIndex((n, i) => n < linhas[i].length) : -1;

  // ---- foco (zoom + destaque): vale o último "foco" que começou, até um "geral"
  const marcos = passos
    .filter((p) => (p.tipo === "foco" || p.tipo === "geral") && t >= p.inicio)
    .sort((a, b) => a.inicio - b.inicio);
  const atual = marcos[marcos.length - 1];
  const foco = atual && atual.tipo === "foco" ? atual : undefined;
  const ultimoFoco = [...marcos].reverse().find((p) => p.tipo === "foco");
  const desde = atual ? t - atual.inicio : 0;
  const ida = spring({ frame: Math.round(desde * fps), fps, config: { damping: 18, mass: 0.8 } });
  const zoom = foco ? ida : atual && atual.tipo === "geral" ? 1 - ida : 0;

  const posTrecho = (p?: Passo) => {
    if (!p || !p.linha) return null;
    const li = p.linha - 1;
    const col = Math.max(0, (linhas[li] || "").indexOf(p.trecho || ""));
    const tam = (p.trecho || linhas[li] || "").length;
    return { li, col, tam };
  };
  const alvo = posTrecho(foco || ultimoFoco);
  const ESCALA = 1.75;
  const corpoH = ED.h - BARRA;
  const ox = alvo ? ESQ + (alvo.col + alvo.tam / 2) * CW : ED.w / 2;
  const oy = alvo ? TOPO + alvo.li * LH + LH / 2 : corpoH / 2;
  const s = 1 + (ESCALA - 1) * zoom;
  const transformar = `translate(${(ED.w / 2 - ox) * zoom}px, ${(corpoH / 2 - oy) * zoom}px) scale(${s})`;

  const rotulo = passos.find((p) => p.tipo === "rotulo" && ativo(p, t));
  const posRotulo = posTrecho(rotulo);
  const pergunta = passos.find((p) => p.tipo === "pergunta" && ativo(p, t));
  const saida = passos.find((p) => p.tipo === "saida" && t >= p.inicio);
  const fim = passos.find((p) => p.tipo === "fim" && t >= p.inicio);

  const entrada = (p: Passo) => spring({ frame: Math.round((t - p.inicio) * fps), fps, config: { damping: 14 } });

  return (
    <AbsoluteFill style={{ background: "radial-gradient(circle at 50% 30%, #23272F 0%, #0E1015 75%)" }}>
      {/* marca e título */}
      <div style={{ position: "absolute", top: 90, width: "100%", textAlign: "center", fontFamily: "'Arial Black', sans-serif",
        fontSize: 30, letterSpacing: 3, color: CORES.creme, opacity: 0.75 }}>{marca}</div>
      <div style={{ position: "absolute", top: 165, width: "100%", textAlign: "center", fontFamily: "'Arial Black', sans-serif",
        fontSize: 64, color: CORES.destaque, textShadow: "0 4px 20px rgba(0,0,0,0.6)" }}>{tituloTela}</div>

      {/* janela do editor */}
      <div style={{ position: "absolute", left: ED.x, top: ED.y, width: ED.w, height: ED.h, borderRadius: 22,
        background: COR.fundo, boxShadow: "0 30px 80px rgba(0,0,0,0.55)", overflow: "hidden" }}>
        <div style={{ height: BARRA, background: COR.barra, display: "flex", alignItems: "center", gap: 12, paddingLeft: 26 }}>
          {["#FF5F56", "#FFBD2E", "#27C93F"].map((c) => (
            <div key={c} style={{ width: 18, height: 18, borderRadius: 9, background: c }} />
          ))}
          <div style={{ marginLeft: 24, fontFamily: FONTE_CODIGO, fontSize: 26, color: "#8B93A1" }}>{arquivo}</div>
        </div>
        <div style={{ position: "relative", height: corpoH, overflow: "hidden" }}>
          <div style={{ position: "absolute", inset: 0, transformOrigin: `${ox}px ${oy}px`, transform: transformar }}>
            {/* destaque do trecho em foco */}
            {alvo && zoom > 0.02 ? (
              <>
                <div style={{ position: "absolute", top: TOPO + alvo.li * LH + 2, left: ESQ + alvo.col * CW - 8,
                  width: alvo.tam * CW + 16, height: LH - 4, borderRadius: 10, border: `3px solid ${CORES.destaque}`,
                  background: "rgba(255,210,63,0.14)", opacity: zoom }} />
                <div style={{ position: "absolute", top: TOPO + (alvo.li + 1) * LH - 2, left: ESQ + alvo.col * CW,
                  width: alvo.tam * CW * Math.min(1, Math.max(0, (desde - 0.35) / 0.4)), height: 5, borderRadius: 3,
                  background: CORES.destaque, opacity: foco ? 1 : zoom }} />
              </>
            ) : null}
            {linhas.map((l, i) => {
              const apagada = alvo && zoom > 0 && i !== alvo.li ? 1 - 0.72 * zoom : 1;
              let usado = 0;
              return (
                <div key={i} style={{ position: "absolute", top: TOPO + i * LH, left: 0, height: LH, display: "flex",
                  alignItems: "center", fontFamily: FONTE_CODIGO, fontSize: FS, whiteSpace: "pre", opacity: apagada }}>
                  <div style={{ width: ESQ - 26, textAlign: "right", color: COR.gutter, marginRight: 26 }}>{i + 1}</div>
                  {cores[i].map((tk, k) => {
                    const sobra = mostrar[i] - usado;
                    usado += tk.t.length;
                    if (sobra <= 0) return null;
                    return <span key={k} style={{ color: tk.c }}>{tk.t.slice(0, sobra)}</span>;
                  })}
                  {i === linhaCursor || (!digitando && i === linhas.length - 1 && t < (digitar ? digitar.inicio + digitar.duracao + 0.6 : 0))
                    ? <span style={{ display: "inline-block", width: 4, height: FS * 1.1, background: "#E6E6E6",
                        marginLeft: 2, opacity: Math.floor(t * 2.5) % 2 ? 0.2 : 1 }} />
                    : null}
                </div>
              );
            })}
            {/* rótulo embaixo do trecho (aumenta junto com o zoom) */}
            {rotulo && posRotulo ? (
              <div style={{ position: "absolute", top: TOPO + (posRotulo.li + 1) * LH + 12,
                left: ESQ + (posRotulo.col + posRotulo.tam / 2) * CW, transform: `translateX(-50%) scale(${entrada(rotulo)})`,
                transformOrigin: "50% 0%" }}>
                <div style={{ width: 0, height: 0, margin: "0 auto", borderLeft: "10px solid transparent",
                  borderRight: "10px solid transparent", borderBottom: `12px solid ${CORES.destaque}` }} />
                <div style={{ background: CORES.destaque, color: "#111", fontFamily: FONTE_CODIGO, fontSize: 24,
                  fontWeight: 700, padding: "6px 14px", borderRadius: 10, whiteSpace: "nowrap" }}>{rotulo.texto}</div>
              </div>
            ) : null}
          </div>
        </div>
      </div>

      {/* pergunta para quem assiste */}
      {pergunta ? (
        <div style={{ position: "absolute", left: 90, right: 90, top: abaixo, padding: "34px 40px", borderRadius: 26,
          background: "#FFD23F", color: "#111", display: "flex", alignItems: "center", gap: 28,
          transform: `scale(${entrada(pergunta)})`, boxShadow: "0 20px 60px rgba(0,0,0,0.5)" }}>
          <div style={{ width: 96, height: 96, borderRadius: 48, background: "#111", color: "#FFD23F", display: "flex",
            alignItems: "center", justifyContent: "center", fontFamily: "'Arial Black', sans-serif", fontSize: 66, flexShrink: 0 }}>?</div>
          <div style={{ fontFamily: "'Arial Black', sans-serif", fontSize: 52, lineHeight: 1.15 }}>{pergunta.texto}</div>
          {/* tempo para pensar */}
          <div style={{ position: "absolute", left: 30, right: 30, bottom: 14, height: 8, borderRadius: 4, background: "rgba(0,0,0,0.15)" }}>
            <div style={{ height: "100%", borderRadius: 4, background: "#111",
              width: `${100 * (1 - Math.min(1, (t - pergunta.inicio) / pergunta.duracao))}%` }} />
          </div>
        </div>
      ) : null}

      {/* saída do terminal */}
      {saida && !fim ? (
        <div style={{ position: "absolute", left: 40, width: 1000, top: abaixo, borderRadius: 18, background: "#0B0D10",
          border: "2px solid #2A2F38", padding: "18px 30px", fontFamily: FONTE_CODIGO, fontSize: 34, color: "#C8F7C5",
          opacity: interpolate(t, [saida.inicio, saida.inicio + 0.3], [0, 1], { extrapolateRight: "clamp" }) }}>
          <div style={{ color: "#6B7380", fontSize: 24, marginBottom: 6 }}>$ {comandoRodar(linguagem, arquivo)}</div>
          <div style={{ display: "flex", gap: (saida.linhas || []).some((l) => l.includes(" ")) ? 4 : 34,
            flexDirection: (saida.linhas || []).some((l) => l.includes(" ")) ? "column" : "row" }}>
            {(saida.linhas || []).map((l, k) => {
              const quando = saida.inicio + (k * saida.duracao * 0.75) / Math.max(1, (saida.linhas || []).length);
              return t >= quando ? (
                <span key={k} style={{ opacity: interpolate(t, [quando, quando + 0.15], [0, 1], { extrapolateRight: "clamp" }) }}>{l}</span>
              ) : null;
            })}
          </div>
        </div>
      ) : null}

      {/* fim */}
      {fim ? (
        <div style={{ position: "absolute", left: 90, right: 90, top: abaixo, padding: "30px 36px", borderRadius: 26,
          background: CORES.destaque, color: "#111", textAlign: "center", fontFamily: "'Arial Black', sans-serif",
          fontSize: 54, transform: `scale(${entrada(fim)})` }}>{fim.texto}</div>
      ) : null}

      <Legendas palavras={palavras} estilo={{ palavrasPorBloco: 3, tamanho: 70, contorno: 8,
        posicao: { top: "75%", left: 60, right: 60 } }} />

      <div style={{ position: "absolute", bottom: 0, left: 0, height: 10, background: CORES.destaque,
        width: `${(frame / durationInFrames) * 100}%` }} />

      {narracao ? <Audio src={staticFile(narracao)} /> : null}
      {musica ? <MusicaDeFundo src={musica} palavras={palavras} baixo={0.06} alto={0.15} /> : null}
      <Efeitos efeitos={efeitos} />
    </AbsoluteFill>
  );
};
