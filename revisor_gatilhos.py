from __future__ import annotations

import csv
import json
import os
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class SugestaoGatilho:
    gatilho: str
    mercado: str
    tipo_acao: str          # AJUSTAR_THRESHOLD | REVISAR_EXECUCAO | PAUSAR_SHADOW | COLETAR_AMOSTRA
    confianca: str            # BAIXA | MEDIA | ALTA
    motivo: str
    parametro_alvo: str
    valor_sugerido: str
    janela_critica: str = "ALL"
    status: str = "PROPOSTA_SHADOW"


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _classificar_acerto(lucro_raw: Any) -> bool | None:
    val = _to_float(lucro_raw)
    if val is None:
        return None
    if val > 0:
        return True
    if val < 0:
        return False
    return None


def _extrair_tempo_bucket(row: dict[str, str]) -> tuple[str, str, bool]:
    minuto = _to_int(row.get("minuto_alerta"))
    veio_fallback = False

    if minuto is None:
        minuto = _to_int(row.get("minuto"))
        if minuto is not None:
            veio_fallback = True

    if minuto is None:
        # Convenção da chave: "{...}_{janela}_{i}" — a janela fica numa
        # posição FIXA (penúltimo token), nunca em qualquer dígito da
        # chave. Antes, o loop varria todos os tokens e, quando o
        # token esperado era inválido, acabava pegando o contador `i`
        # seguinte por engano, fabricando minuto/janela falsos em vez
        # de cair em MIN_NA.
        chave = str(row.get("chave_dedup") or "")
        tokens = chave.split("_")
        if len(tokens) >= 2 and tokens[-2].isdigit():
            janela_idx = int(tokens[-2])
            if 0 <= janela_idx <= 6:
                minuto = janela_idx * 15 + 7
                veio_fallback = True

    if minuto is None:
        periodo = str(
            row.get("periodo_alerta") or row.get("tempo_jogo") or row.get("periodo") or "DESCONHECIDO"
        ).strip().upper()
        if periodo not in {"1T", "2T"}:
            periodo = "DESCONHECIDO"
        return periodo, "MIN_NA", True

    periodo_gravado = str(row.get("periodo_alerta") or "").strip().upper()
    periodo = periodo_gravado if periodo_gravado in {"1T", "2T"} else ("1T" if minuto <= 45 else "2T")
    inicio = (minuto // 15) * 15
    fim = min(inicio + 14, 90)
    return periodo, f"{inicio:02d}-{fim:02d}'", veio_fallback


def _agregar_metricas(rows: list[dict[str, str]]) -> dict[str, Any]:
    lucros_t = [v for r in rows if (v := _to_float(r.get("lucro_teorico_u"))) is not None]
    lucros_r = [v for r in rows if (v := _to_float(r.get("lucro_real_u"))) is not None]
    slips = [v for r in rows if (v := _to_float(r.get("slippage_pct"))) is not None]

    ac_t = [c for r in rows if (c := _classificar_acerto(r.get("lucro_teorico_u"))) is not None]
    ac_r = [c for r in rows if (c := _classificar_acerto(r.get("lucro_real_u"))) is not None]

    n_total = len(rows)
    n_exec = len(lucros_r)
    roi_t = (sum(lucros_t) / len(lucros_t) * 100.0) if lucros_t else None
    roi_r = (sum(lucros_r) / n_exec * 100.0) if n_exec else None
    slip_med = (sum(slips) / len(slips)) if slips else None

    acr_t = (sum(1 for x in ac_t if x) / len(ac_t) * 100.0) if ac_t else None
    acr_r = (sum(1 for x in ac_r if x) / len(ac_r) * 100.0) if ac_r else None
    delta_acr = (acr_r - acr_t) if (acr_r is not None and acr_t is not None) else None

    parciais = sum(1 for r in rows if "PARCIAL" in (r.get("qualidade_dados") or "").upper())
    pct_parcial = (parciais / n_total * 100.0) if n_total else 0.0

    return {
        "n_alertas": n_total,
        "n_resolv_t": len(lucros_t),
        "n_exec": n_exec,
        "roi_teor_pct": round(roi_t, 2) if roi_t is not None else None,
        "roi_real_pct": round(roi_r, 2) if roi_r is not None else None,
        "slip_med_pct": round(slip_med, 2) if slip_med is not None else None,
        "acr_teor_pct": round(acr_t, 2) if acr_t is not None else None,
        "acr_real_pct": round(acr_r, 2) if acr_r is not None else None,
        "delta_acr_pp": round(delta_acr, 2) if delta_acr is not None else None,
        "pct_parcial_free": round(pct_parcial, 1),
    }


_MIN_RESOLV_CORTE = 6  # amostra mínima (teórica) para um corte entrar na disputa de "pior janela"


def _score_corte(m: dict[str, Any]) -> float:
    # delta_acr_pp (divergência real vs. teórico) é o sinal de problema de
    # EXECUÇÃO que este módulo existe para caçar, então domina o score.
    # roi_teor_pct entra só como desempate leve: sem isso, uma janela que é
    # simplesmente "aposta ruim" (ROI teórico bem negativo, mas delta == 0,
    # ou seja, o real já acompanha o teórico) vencia uma janela onde o
    # modelo acerta na teoria mas a execução real destrói o resultado — que
    # é o caso que de fato interessa sinalizar.
    roi = m["roi_teor_pct"] if m["roi_teor_pct"] is not None else 0.0
    delta = m["delta_acr_pp"] if m["delta_acr_pp"] is not None else 0.0
    return min(delta * 2.0, 0.0) + min(roi, 0.0) * 0.1


def _detectar_pior_janela(rows: list[dict[str, str]]) -> dict[str, Any]:
    por_periodo: dict[str, list[dict[str, str]]] = defaultdict(list)
    por_janela: dict[str, list[dict[str, str]]] = defaultdict(list)
    situacoes: dict[str, int] = defaultdict(int)
    n_fallback = 0

    for r in rows:
        periodo, janela, fb = _extrair_tempo_bucket(r)
        if fb:
            n_fallback += 1
        sit = str(r.get("situacao_alerta") or "SEM_SITUACAO").strip()
        situacoes[sit] += 1
        por_periodo[periodo].append(r)
        por_janela[janela].append(r)

    cortes_periodo = {k: _agregar_metricas(v) for k, v in sorted(por_periodo.items())}
    cortes_janela = {k: _agregar_metricas(v) for k, v in sorted(por_janela.items())}

    pior_label = "ALL"
    pior_score = float("inf")  # qualquer corte elegível (mesmo score == 0.0) deve
    # substituir o default "ALL" — com sentinela em 0.0, um corte legítimo mas
    # neutro (ex.: sem lucro_real_u, delta_acr_pp vira None→0) nunca vencia.

    for label, m in cortes_periodo.items():
        if m["n_resolv_t"] < _MIN_RESOLV_CORTE:
            continue
        score = _score_corte(m)
        if score < pior_score:
            pior_score = score
            pior_label = f"PERIODO_{label}"

    for label, m in cortes_janela.items():
        if m["n_resolv_t"] < _MIN_RESOLV_CORTE:
            continue
        score = _score_corte(m)
        if score < pior_score:
            pior_score = score
            pior_label = f"MIN_{label}"

    return {
        "pior_janela": pior_label,
        "por_periodo": cortes_periodo,
        "por_janela": cortes_janela,
        "n_fallback_tempo": n_fallback,
        "pct_fallback_tempo": round((n_fallback / len(rows) * 100.0), 1) if rows else 0.0,
        "situacoes_alerta": dict(sorted(situacoes.items())),
    }


def _gerar_hipoteses_llm(parecer_json: dict[str, Any]) -> dict[str, Any] | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None

    model = os.getenv("REVISOR_GEMINI_MODEL", "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    prompt = (
        "Você é um analista quantitativo de apostas esportivas ao vivo. "
        "Com base exclusivamente no JSON agregado abaixo, proponha até 5 hipóteses "
        "objetivas de teste A/B em shadow mode para os gatilhos. Não invente números. "
        "Responda APENAS com JSON válido no formato "
        "{\"hipoteses\": [{\"grupo\": \"\", \"mercado\": \"\", \"hipotese\": \"\", \"criterio_validacao\": \"\"}]}.\n\n"
        + json.dumps(
            {
                "resumo_grupos": parecer_json.get("resumo_grupos", []),
                "sugestoes_deterministicas": parecer_json.get("sugestoes", []),
            },
            ensure_ascii=False,
        )
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        texto = (
            body.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        parsed = json.loads(texto)
        if isinstance(parsed, dict) and isinstance(parsed.get("hipoteses"), list):
            return {
                "modelo": model,
                "origem": "llm",
                "hipoteses": parsed["hipoteses"][:5],
            }
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError):
        return None
    return None


def analisar_relatorios(
    csv_path: str = "alertas_conciliados.csv",
    min_exec_decisao: int = 20,
    min_teor_decisao: int = 40,
    delta_acr_limite: float = -5.0,
    slip_limite: float = -5.0,
    usar_llm: bool = True,
) -> dict[str, Any]:
    caminho = Path(csv_path)
    if not caminho.exists():
        raise FileNotFoundError(f"Relatório não encontrado: {csv_path}")

    grupos: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    with caminho.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            gatilho = (row.get("gatilho") or "OUTRO").strip()
            subtipo = (row.get("subtipo_odd2") or "").strip()
            rotulo = f"{gatilho}:{subtipo}" if gatilho == "FAV_ODD2_DOMINIO" and subtipo else gatilho
            mercado = (row.get("mercado_auditado") or "DESCONHECIDO").strip()
            grupos[(rotulo, mercado)].append(row)

    sugestoes: list[SugestaoGatilho] = []
    resumo_grupos: list[dict[str, Any]] = []

    for (rotulo, mercado), rows in sorted(grupos.items()):
        base = _agregar_metricas(rows)
        janelas = _detectar_pior_janela(rows)
        pior_janela = janelas["pior_janela"]

        n_exec = base["n_exec"]
        n_resolv_t = base["n_resolv_t"]
        roi_t = base["roi_teor_pct"]
        slip_med = base["slip_med_pct"]
        delta_acr = base["delta_acr_pp"]
        pct_parcial = base["pct_parcial_free"]

        resumo_grupos.append({
            "grupo": rotulo,
            "mercado": mercado,
            **base,
            "pior_janela": pior_janela,
            "cortes_tempo": janelas,
        })

        if janelas["pct_fallback_tempo"] >= 30.0:
            sugestoes.append(SugestaoGatilho(
                gatilho=rotulo,
                mercado=mercado,
                tipo_acao="REVISAR_EXECUCAO",
                confianca="MEDIA",
                motivo=f"{janelas['pct_fallback_tempo']:.1f}% dos alertas sem minuto_alerta (fallback de tempo).",
                parametro_alvo="telemetria_alerta",
                valor_sugerido="garantir snapshot minuto_alerta/situacao_alerta no disparo",
                janela_critica=pior_janela,
            ))

        if n_exec < min_exec_decisao and n_resolv_t < min_teor_decisao:
            sugestoes.append(SugestaoGatilho(
                gatilho=rotulo,
                mercado=mercado,
                tipo_acao="COLETAR_AMOSTRA",
                confianca="BAIXA",
                motivo=f"Amostra insuficiente (n_exec={n_exec}, n_teor={n_resolv_t}).",
                parametro_alvo="min_exec_alerta",
                valor_sugerido=f"manter até >= {min_exec_decisao} execuções",
                janela_critica=pior_janela,
            ))
            continue

        if delta_acr is not None and delta_acr < delta_acr_limite:
            if slip_med is not None and slip_med < slip_limite:
                sugestoes.append(SugestaoGatilho(
                    gatilho=rotulo,
                    mercado=mercado,
                    tipo_acao="REVISAR_EXECUCAO",
                    confianca="ALTA",
                    motivo=f"Delta ACR {delta_acr:+.2f} pp com slippage {slip_med:+.2f}% (foco em {pior_janela}).",
                    parametro_alvo="janela_execucao / filtro_liquidez",
                    valor_sugerido="exigir atraso <= 15s ou cancelar se odd cair > 5%",
                    janela_critica=pior_janela,
                ))
            else:
                sugestoes.append(SugestaoGatilho(
                    gatilho=rotulo,
                    mercado=mercado,
                    tipo_acao="AJUSTAR_THRESHOLD",
                    confianca="MEDIA",
                    motivo=f"Delta ACR {delta_acr:+.2f} pp sem slippage extremo (foco em {pior_janela}).",
                    parametro_alvo="criterio_dominio_ou_janela",
                    valor_sugerido=f"restringir/elevar corte em {pior_janela} ou exigir vermelho_zebra >= 1",
                    janela_critica=pior_janela,
                ))

        if pct_parcial >= 50.0 and (roi_t is not None and roi_t < 0):
            sugestoes.append(SugestaoGatilho(
                gatilho=rotulo,
                mercado=mercado,
                tipo_acao="AJUSTAR_THRESHOLD",
                confianca="MEDIA",
                motivo=f"{pct_parcial:.1f}% em PARCIAL_FREE com ROI teórico {roi_t:+.2f}%.",
                parametro_alvo="permitir_parcial_free",
                valor_sugerido="false (exigir STATS_OK no gatilho)",
                janela_critica=pior_janela,
            ))

        if roi_t is not None and roi_t < -8.0 and n_resolv_t >= min_teor_decisao:
            sugestoes.append(SugestaoGatilho(
                gatilho=rotulo,
                mercado=mercado,
                tipo_acao="PAUSAR_SHADOW",
                confianca="ALTA",
                motivo=f"ROI teórico {roi_t:+.2f}% em {n_resolv_t} alertas (pior corte: {pior_janela}).",
                parametro_alvo="habilitado",
                valor_sugerido="false em produção; mover para shadow",
                janela_critica=pior_janela,
            ))

    parecer: dict[str, Any] = {
        "resumo_grupos": resumo_grupos,
        "sugestoes": [asdict(s) for s in sugestoes],
        "camada_llm": {"origem": "fallback_deterministico", "hipoteses": []},
    }

    if usar_llm:
        llm_out = _gerar_hipoteses_llm(parecer)
        if llm_out is not None:
            parecer["camada_llm"] = llm_out

    return parecer


def formatar_resumo_telegram(parecer: dict[str, Any], limite_itens: int = 6) -> str:
    sugestoes = parecer.get("sugestoes", [])
    prioridade = {"PAUSAR_SHADOW": 0, "REVISAR_EXECUCAO": 1, "AJUSTAR_THRESHOLD": 2, "COLETAR_AMOSTRA": 3}
    ordenadas = sorted(sugestoes, key=lambda s: prioridade.get(s.get("tipo_acao", ""), 9))

    linhas = ["🧠 <b>REVISOR SEMANAL DE GATILHOS (SHADOW)</b>"]
    for s in ordenadas[:limite_itens]:
        linhas.append(
            f"• <code>{s['gatilho']}</code> [{s['mercado']}] ({s['janela_critica']}) → "
            f"<b>{s['tipo_acao']}</b>: {s['valor_sugerido']}"
        )
    if len(ordenadas) > limite_itens:
        linhas.append(f"<i>+{len(ordenadas) - limite_itens} sugestões em sugestoes_gatilhos.json</i>")

    llm = parecer.get("camada_llm", {})
    if llm.get("origem") == "llm" and llm.get("hipoteses"):
        linhas.append(f"\n🤖 <b>Hipóteses LLM ({llm.get('modelo')}):</b>")
        for h in llm["hipoteses"][:3]:
            linhas.append(f"- {h.get('grupo')}: {h.get('hipotese')}")
    return "\n".join(linhas)


def salvar_parecer(parecer: dict[str, Any], saida_json: str = "sugestoes_gatilhos.json") -> None:
    Path(saida_json).write_text(json.dumps(parecer, indent=2, ensure_ascii=False), encoding="utf-8")


def enviar_telegram_se_configurado(texto: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = json.dumps({
        "chat_id": chat_id,
        "text": texto[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=15):
        pass


if __name__ == "__main__":
    resultado = analisar_relatorios()
    salvar_parecer(resultado)
    resumo = formatar_resumo_telegram(resultado)
    Path("resumo_revisor_tg.txt").write_text(resumo, encoding="utf-8")
    enviar_telegram_se_configurado(resumo)
    print(f"Grupos: {len(resultado['resumo_grupos'])} | Sugestões: {len(resultado['sugestoes'])} | LLM: {resultado['camada_llm']['origem']}")