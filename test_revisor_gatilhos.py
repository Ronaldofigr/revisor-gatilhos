from __future__ import annotations

import csv
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import revisor_gatilhos as rev


COLUNAS_CSV = [
    "gatilho",
    "subtipo_odd2",
    "mercado_auditado",
    "chave_dedup",
    "minuto",
    "minuto_alerta",
    "periodo_alerta",
    "placar_alerta",
    "placar_casa_alerta",
    "placar_fora_alerta",
    "diff_gols_fav_alerta",
    "situacao_alerta",
    "qualidade_dados",
    "lucro_teorico_u",
    "lucro_real_u",
    "slippage_pct",
    "acr_teor_pct",
    "acr_real_pct",
    "delta_acr_pp",
    "flag_desvio_acr",
]


def _escrever_csv_sintetico(caminho: Path, *, simular_fallback_telemetria: bool = False) -> None:
    linhas: list[dict[str, str]] = []

    for i in range(24):
        minuto = 80 if i < 16 else 35
        periodo = "2T" if minuto > 45 else "1T"
        janela = minuto // 15
        teor_win = i < 14
        real_win = i < 7
        linhas.append({
            "gatilho": "FAV_ODD2_DOMINIO",
            "subtipo_odd2": "PRE_ODD2",
            "mercado_auditado": "RESULTADO_1X2",
            "chave_dedup": f"FAV_ODD2_DOM_PRE_ODD2_EMPATE_{janela}_{i}",
            "minuto": "" if simular_fallback_telemetria else str(minuto),
            "minuto_alerta": "" if simular_fallback_telemetria else str(minuto),
            "periodo_alerta": "" if simular_fallback_telemetria else periodo,
            "placar_alerta": "1x1",
            "placar_casa_alerta": "1",
            "placar_fora_alerta": "1",
            "diff_gols_fav_alerta": "0",
            "situacao_alerta": "EMPATE_PRE_ODD2",
            "qualidade_dados": "STATS_OK",
            "lucro_teorico_u": "1.10" if teor_win else "-1.00",
            "lucro_real_u": "0.95" if real_win else "-1.00",
            "slippage_pct": "-7.5",
            "acr_teor_pct": "58.33",
            "acr_real_pct": "29.17",
            "delta_acr_pp": "-29.16",
            "flag_desvio_acr": "ALERTA_DESVIO_ACR",
        })

    for i in range(42):
        minuto = 62 if i < 20 else 25
        periodo = "2T" if minuto > 45 else "1T"
        janela = minuto // 15
        linhas.append({
            "gatilho": "FAV_ODD2_DOMINIO",
            "subtipo_odd2": "ESTICOU_LIVE",
            "mercado_auditado": "GOLS_FT",
            "chave_dedup": f"FAV_ODD2_DOM_ESTICOU_LIVE_GOLS_{janela}_{i}",
            "minuto": str(minuto),
            "minuto_alerta": "" if simular_fallback_telemetria else str(minuto),
            "periodo_alerta": "" if simular_fallback_telemetria else periodo,
            "placar_alerta": "0x0",
            "placar_casa_alerta": "0",
            "placar_fora_alerta": "0",
            "diff_gols_fav_alerta": "0",
            "situacao_alerta": "EMPATE_ESTICOU_LIVE",
            "qualidade_dados": "PARCIAL_FREE" if i < 30 else "STATS_OK",
            "lucro_teorico_u": "-1.00" if i < 28 else "0.90",
            "lucro_real_u": "",
            "slippage_pct": "",
            "acr_teor_pct": "33.33",
            "acr_real_pct": "",
            "delta_acr_pp": "",
            "flag_desvio_acr": "AMOSTRA_BAIXA",
        })

    for i in range(5):
        linhas.append({
            "gatilho": "FAV_ATRAS_CEDO",
            "subtipo_odd2": "",
            "mercado_auditado": "RESULTADO_DNB",
            "chave_dedup": f"FAV_ATRAS_1_{i}",
            "minuto": "20",
            "minuto_alerta": "" if simular_fallback_telemetria else "20",
            "periodo_alerta": "" if simular_fallback_telemetria else "1T",
            "placar_alerta": "0x1",
            "placar_casa_alerta": "0",
            "placar_fora_alerta": "1",
            "diff_gols_fav_alerta": "-1",
            "situacao_alerta": "ATRAS_1_CEDO",
            "qualidade_dados": "STATS_OK",
            "lucro_teorico_u": "0.50" if i % 2 == 0 else "-1.00",
            "lucro_real_u": "0.45" if i == 0 else "",
            "slippage_pct": "-1.0" if i == 0 else "",
            "acr_teor_pct": "60.00",
            "acr_real_pct": "100.00",
            "delta_acr_pp": "+40.00",
            "flag_desvio_acr": "AMOSTRA_BAIXA",
        })

    with caminho.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUNAS_CSV)
        writer.writeheader()
        writer.writerows(linhas)


class TestRevisorGatilhos(unittest.TestCase):
    def _rodar_sem_rede(self, csv_path: Path) -> dict:
        env_sem_chave = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        with patch.dict(os.environ, env_sem_chave, clear=True), patch.object(
            rev.urllib.request, "urlopen", side_effect=AssertionError("Rede não deve ser chamada")
        ):
            return rev.analisar_relatorios(csv_path=str(csv_path), usar_llm=True)

    def test_analise_completa_e_fallback_llm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "alertas_conciliados.csv"
            _escrever_csv_sintetico(csv_path, simular_fallback_telemetria=False)
            parecer = self._rodar_sem_rede(csv_path)

            self.assertEqual(parecer["camada_llm"]["origem"], "fallback_deterministico")
            self.assertEqual(parecer["camada_llm"]["hipoteses"], [])

            grupos_por_chave = {(g["grupo"], g["mercado"]): g for g in parecer["resumo_grupos"]}
            g_pre = grupos_por_chave[("FAV_ODD2_DOMINIO:PRE_ODD2", "RESULTADO_1X2")]
            self.assertEqual(g_pre["pior_janela"], "PERIODO_2T")
            self.assertEqual(g_pre["cortes_tempo"]["pct_fallback_tempo"], 0.0)
            self.assertEqual(g_pre["cortes_tempo"]["situacoes_alerta"], {"EMPATE_PRE_ODD2": 24})

            acoes_pre = {s["tipo_acao"] for s in parecer["sugestoes"] if s["gatilho"] == "FAV_ODD2_DOMINIO:PRE_ODD2"}
            self.assertIn("REVISAR_EXECUCAO", acoes_pre)

            acoes_live = {s["tipo_acao"] for s in parecer["sugestoes"] if s["gatilho"] == "FAV_ODD2_DOMINIO:ESTICOU_LIVE"}
            self.assertIn("PAUSAR_SHADOW", acoes_live)
            self.assertIn("AJUSTAR_THRESHOLD", acoes_live)

            acoes_atras = {s["tipo_acao"] for s in parecer["sugestoes"] if s["gatilho"] == "FAV_ATRAS_CEDO"}
            self.assertEqual(acoes_atras, {"COLETAR_AMOSTRA"})

    def test_alerta_pct_fallback_tempo_quando_sem_minuto_alerta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "alertas_conciliados.csv"
            _escrever_csv_sintetico(csv_path, simular_fallback_telemetria=True)
            parecer = self._rodar_sem_rede(csv_path)

            sugestoes_telemetria = [
                s
                for s in parecer["sugestoes"]
                if s["gatilho"] == "FAV_ODD2_DOMINIO:PRE_ODD2"
                and s["parametro_alvo"] == "telemetria_alerta"
            ]
            self.assertEqual(len(sugestoes_telemetria), 1)
            self.assertEqual(sugestoes_telemetria[0]["tipo_acao"], "REVISAR_EXECUCAO")

    def test_fallback_chave_dedup_gera_janela_min_e_nao_marca_min_na(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "alertas_conciliados.csv"
            linhas = [
                {
                    "gatilho": "FAV_ODD2_DOMINIO",
                    "subtipo_odd2": "PRE_ODD2",
                    "mercado_auditado": "RESULTADO_1X2",
                    "chave_dedup": f"FAV_ODD2_DOM_PRE_ODD2_EMPATE_{idx}_{i}",
                    "minuto": "",
                    "minuto_alerta": "",
                    "periodo_alerta": "",
                    "placar_alerta": "1x1",
                    "placar_casa_alerta": "1",
                    "placar_fora_alerta": "1",
                    "diff_gols_fav_alerta": "0",
                    "situacao_alerta": "EMPATE_PRE_ODD2",
                    "qualidade_dados": "STATS_OK",
                    "lucro_teorico_u": "1.00" if (idx == 5 and i % 2 == 0) or (idx == 1 and i == 5) else "-1.00",
                    "lucro_real_u": "",
                    "slippage_pct": "",
                    "acr_teor_pct": "50.00",
                    "acr_real_pct": "",
                    "delta_acr_pp": "",
                    "flag_desvio_acr": "AMOSTRA_BAIXA",
                }
                for idx in (5, 1)
                for i in range(6)
            ]
            with csv_path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=COLUNAS_CSV)
                writer.writeheader()
                writer.writerows(linhas)

            parecer = self._rodar_sem_rede(csv_path)
            cortes = parecer["resumo_grupos"][0]["cortes_tempo"]
            self.assertIn("75-89'", cortes["por_janela"])
            self.assertIn("15-29'", cortes["por_janela"])
            self.assertNotIn("MIN_NA", cortes["por_janela"])
            self.assertEqual(cortes["n_fallback_tempo"], 12)
            self.assertEqual(cortes["pct_fallback_tempo"], 100.0)

    def test_chave_dedup_sem_indice_valido_cai_em_min_na_e_preserva_periodo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "alertas_conciliados.csv"
            chaves_invalidas = [
                "FAV_ODD2_DOM_PRE_ODD2_EMPATE_9_0",
                "FAV_ODD2_DOM_PRE_ODD2_EMPATE_SEM_INDICE_1",
                "FAV_ODD2_DOM_PRE_ODD2_EMPATE_12_2",
            ]
            linhas = [
                {
                    "gatilho": "FAV_ODD2_DOMINIO",
                    "subtipo_odd2": "PRE_ODD2",
                    "mercado_auditado": "RESULTADO_1X2",
                    "chave_dedup": chaves_invalidas[i % len(chaves_invalidas)],
                    "minuto": "",
                    "minuto_alerta": "",
                    "periodo_alerta": "2T",
                    "placar_alerta": "1x1",
                    "placar_casa_alerta": "1",
                    "placar_fora_alerta": "1",
                    "diff_gols_fav_alerta": "0",
                    "situacao_alerta": "EMPATE_PRE_ODD2",
                    "qualidade_dados": "STATS_OK",
                    "lucro_teorico_u": "1.00" if i % 2 == 0 else "-1.00",
                    "lucro_real_u": "",
                    "slippage_pct": "",
                    "acr_teor_pct": "50.00",
                    "acr_real_pct": "",
                    "delta_acr_pp": "",
                    "flag_desvio_acr": "AMOSTRA_BAIXA",
                }
                for i in range(6)
            ]
            with csv_path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=COLUNAS_CSV)
                writer.writeheader()
                writer.writerows(linhas)

            parecer = self._rodar_sem_rede(csv_path)
            grupo = parecer["resumo_grupos"][0]
            cortes = grupo["cortes_tempo"]
            self.assertIn("MIN_NA", cortes["por_janela"])
            self.assertEqual(cortes["por_janela"]["MIN_NA"]["n_alertas"], 6)
            self.assertFalse(any(k.endswith("'") for k in cortes["por_janela"]))
            self.assertIn("2T", cortes["por_periodo"])
            self.assertEqual(grupo["pior_janela"], "PERIODO_2T")
            self.assertEqual(cortes["n_fallback_tempo"], 6)
            self.assertEqual(cortes["pct_fallback_tempo"], 100.0)


if __name__ == "__main__":
    unittest.main()