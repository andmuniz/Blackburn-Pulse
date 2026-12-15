# app/routes/api/analytics.py
# Rota: GET /api/analytics/dados

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Query

from app.core.database import get_db_connection
from app.services.energia_service import (
    calcular_custo,
    obter_data_inicio_ciclo,
    obter_janela_ciclo_anterior,
    calcular_mes_referencia_ciclo,
    calcular_mes_referencia_ciclo_aberto,
    construir_comparativo_ciclos,
    parse_data_br,
    chave_ordenacao_mes_ref,
    calcular_bloqueio_edicao_fatura,
)

router = APIRouter()


@router.get("/api/analytics/dados")
def api_analytics_dados(
    periodo: str = Query("ciclo_atual"),
    data_inicio: Optional[str] = Query(None),
    data_fim: Optional[str] = Query(None),
    fatura_id: Optional[int] = Query(None),
):
    conn = get_db_connection()
    try:
        return _executar_analytics_dados(conn, periodo, data_inicio, data_fim, fatura_id)
    finally:
        conn.close()


def _executar_analytics_dados(
    conn: sqlite3.Connection,
    periodo: str,
    data_inicio: Optional[str],
    data_fim: Optional[str],
    fatura_id: Optional[int],
):
    cursor = conn.cursor()
    cursor.execute("SELECT chave, valor FROM configuracoes")
    config = dict(cursor.fetchall())
    cursor.execute("SELECT chave, valor FROM configuracoes_texto")
    cfg_txt = dict(cursor.fetchall()) if cursor else {}

    bandeira_tipo = cfg_txt.get("bandeira_tipo", "verde").strip().lower()
    config["bandeira_tipo"] = bandeira_tipo

    agora = datetime.now()
    dia_fechamento = int(float(config.get("dia_fechamento", 5)))
    dt_ini_aberto = obter_data_inicio_ciclo(config, cfg_txt, agora)
    dt_ini_formatada = dt_ini_aberto.strftime("%d/%m/%Y")
    mes_ref_aberto = calcular_mes_referencia_ciclo_aberto(dt_ini_aberto, dia_fechamento, agora)

    filtro_sql = ""
    params = []
    fatura_selecionada = None
    filtro_inicio_iso = dt_ini_aberto.strftime("%Y-%m-%d")
    filtro_fim_iso = agora.strftime("%Y-%m-%d")
    periodo_descricao = ""

    if periodo == "ciclo_atual":
        filtro_sql = "WHERE timestamp >= ?"
        params = [f"{filtro_inicio_iso} 00:00:00"]
        periodo_descricao = f"Ciclo Atual • Ref. {mes_ref_aberto} ({dt_ini_formatada} até Hoje)"
    elif periodo == "fatura" and fatura_id is not None:
        cursor.execute(
            "SELECT id, mes_referencia, data_inicio, data_fim, consumo_kwh, valor_total, detalhes_json "
            "FROM faturas_historico WHERE id = ?",
            (fatura_id,),
        )
        row_fat = cursor.fetchone()
        if row_fat:
            dt_f_ini = parse_data_br(row_fat[2]) or dt_ini_aberto
            dt_f_fim = parse_data_br(row_fat[3]) or agora
            filtro_inicio_iso = dt_f_ini.strftime("%Y-%m-%d")
            filtro_fim_iso = dt_f_fim.strftime("%Y-%m-%d")
            filtro_sql = "WHERE timestamp >= ? AND timestamp <= ?"
            params = [f"{filtro_inicio_iso} 00:00:00", f"{filtro_fim_iso} 23:59:59"]
            det_f = json.loads(row_fat[6]) if row_fat[6] else calcular_custo(float(row_fat[4] or 0.0), config)
            fatura_selecionada = {
                "id": row_fat[0],
                "mes_referencia": row_fat[1],
                "consumo_kwh": float(row_fat[4] or 0.0),
                "custos": det_f,
                "dias": max(1, (dt_f_fim.date() - dt_f_ini.date()).days + 1),
            }
            periodo_descricao = f"Fatura Fechada • Ref. {row_fat[1]} ({dt_f_ini.strftime('%d/%m/%Y')} a {dt_f_fim.strftime('%d/%m/%Y')})"
        else:
            periodo = "ciclo_atual"
            filtro_sql = "WHERE timestamp >= ?"
            params = [f"{filtro_inicio_iso} 00:00:00"]
            periodo_descricao = f"Ciclo Atual • Ref. {mes_ref_aberto} ({dt_ini_formatada} até Hoje)"
    elif periodo == "ciclo_anterior":
        cursor.execute(
            "SELECT id, mes_referencia, data_inicio, data_fim, consumo_kwh, valor_total, detalhes_json "
            "FROM faturas_historico ORDER BY id DESC LIMIT 1"
        )
        row_fat = cursor.fetchone()
        if row_fat:
            dt_f_ini = parse_data_br(row_fat[2]) or dt_ini_aberto
            dt_f_fim = parse_data_br(row_fat[3]) or agora
            filtro_inicio_iso = dt_f_ini.strftime("%Y-%m-%d")
            filtro_fim_iso = dt_f_fim.strftime("%Y-%m-%d")
            filtro_sql = "WHERE timestamp >= ? AND timestamp <= ?"
            params = [f"{filtro_inicio_iso} 00:00:00", f"{filtro_fim_iso} 23:59:59"]
            det_f = json.loads(row_fat[6]) if row_fat[6] else calcular_custo(float(row_fat[4] or 0.0), config)
            fatura_selecionada = {
                "id": row_fat[0],
                "mes_referencia": row_fat[1],
                "consumo_kwh": float(row_fat[4] or 0.0),
                "custos": det_f,
                "dias": max(1, (dt_f_fim.date() - dt_f_ini.date()).days + 1),
            }
            periodo_descricao = f"Ciclo Anterior • Ref. {row_fat[1]} ({dt_f_ini.strftime('%d/%m/%Y')} a {dt_f_fim.strftime('%d/%m/%Y')})"
        else:
            dt_ant_ini, dt_ant_fim = obter_janela_ciclo_anterior(dt_ini_aberto, dia_fechamento)
            mes_ref_ant = calcular_mes_referencia_ciclo(dt_ant_ini, dt_ant_fim + timedelta(days=1))
            filtro_inicio_iso = dt_ant_ini.strftime("%Y-%m-%d")
            filtro_fim_iso = dt_ant_fim.strftime("%Y-%m-%d")
            filtro_sql = "WHERE timestamp >= ? AND timestamp <= ?"
            params = [f"{filtro_inicio_iso} 00:00:00", f"{filtro_fim_iso} 23:59:59"]
            periodo_descricao = f"Ciclo Anterior • Ref. {mes_ref_ant} ({dt_ant_ini.strftime('%d/%m/%Y')} a {dt_ant_fim.strftime('%d/%m/%Y')})"
    elif periodo == "24h":
        # Pega a partir de 00:00:00 do dia de hoje para não misturar
        # as mesmas horas de ontem com as de hoje
        filtro_sql = "WHERE timestamp >= date('now', 'localtime', 'start of day')"
        filtro_inicio_iso = agora.strftime("%Y-%m-%d")
        filtro_fim_iso = agora.strftime("%Y-%m-%d")
        periodo_descricao = f"Hoje ({agora.strftime('%d/%m/%Y')})"
    elif periodo == "7d":
        filtro_sql = "WHERE timestamp >= date('now', 'localtime', '-7 days')"
        filtro_inicio_iso = (agora - timedelta(days=7)).strftime("%Y-%m-%d")
        filtro_fim_iso = agora.strftime("%Y-%m-%d")
        periodo_descricao = "Últimos 7 Dias"
    elif periodo == "30d":
        filtro_sql = "WHERE timestamp >= date('now', 'localtime', '-30 days')"
        filtro_inicio_iso = (agora - timedelta(days=30)).strftime("%Y-%m-%d")
        filtro_fim_iso = agora.strftime("%Y-%m-%d")
        periodo_descricao = "Últimos 30 Dias"
    elif periodo == "mes_atual":
        filtro_sql = "WHERE timestamp >= date('now', 'localtime', 'start of month')"
        filtro_inicio_iso = agora.replace(day=1).strftime("%Y-%m-%d")
        filtro_fim_iso = agora.strftime("%Y-%m-%d")
        periodo_descricao = f"Mês Calendário ({agora.strftime('%m/%Y')})"
    elif periodo == "ano":
        filtro_sql = "WHERE timestamp >= date('now', 'localtime', '-12 months')"
        filtro_inicio_iso = (agora - timedelta(days=365)).strftime("%Y-%m-%d")
        filtro_fim_iso = agora.strftime("%Y-%m-%d")
        periodo_descricao = "Histórico por Ciclos (Últimos 12 Ciclos)"
    elif periodo == "custom" and data_inicio and data_fim:
        filtro_sql = "WHERE timestamp >= ? AND timestamp <= ?"
        params = [f"{data_inicio} 00:00:00", f"{data_fim} 23:59:59"]
        filtro_inicio_iso = data_inicio
        filtro_fim_iso = data_fim
        try:
            di_br = datetime.strptime(data_inicio, "%Y-%m-%d").strftime("%d/%m/%Y")
            df_br = datetime.strptime(data_fim, "%Y-%m-%d").strftime("%d/%m/%Y")
            periodo_descricao = f"Personalizado ({di_br} a {df_br})"
        except Exception:
            periodo_descricao = f"Personalizado ({data_inicio} a {data_fim})"
    else:
        filtro_sql = "WHERE timestamp >= ?"
        params = [f"{filtro_inicio_iso} 00:00:00"]
        periodo_descricao = f"Ciclo Atual • Ref. {mes_ref_aberto} ({dt_ini_formatada} até Hoje)"

    # Comparativo por Ciclo (Últimos 12 Ciclos) — calculado uma vez e reutilizado em periodo=='ano'
    comparativo_ciclos = construir_comparativo_ciclos(cursor, config, cfg_txt, limite_ciclos=12)

    # Curva Temporal Principal
    labels_tempo = []
    kwh_tempo = []
    custos_tempo = []

    if periodo == "24h":
        cursor.execute(f"""
            SELECT strftime('%H:00', timestamp) as hora, (MAX(kwh) - MIN(kwh)) as consumo
            FROM historico_consumo
            {filtro_sql}
            GROUP BY strftime('%H', timestamp)
            ORDER BY hora ASC
        """, params)
        rows_tempo = cursor.fetchall()
        mapa_h = {r[0]: round(r[1] or 0.0, 3) for r in rows_tempo}
        for h in range(24):
            h_str = f"{h:02d}:00"
            labels_tempo.append(h_str)
            c_h = mapa_h.get(h_str, 0.0)
            kwh_tempo.append(c_h)
            custos_tempo.append(round(calcular_custo(c_h, config)["total"] - config.get("cosip", 12.50), 2) if c_h > 0 else 0.0)
    elif periodo == "ano":
        labels_tempo = comparativo_ciclos["labels"]
        kwh_tempo = comparativo_ciclos["kwh"]
        custos_tempo = comparativo_ciclos["custos"]
    else:
        cursor.execute(f"""
            SELECT date(timestamp) as dia, (MAX(kwh) - MIN(kwh)) as consumo
            FROM historico_consumo
            {filtro_sql}
            GROUP BY date(timestamp)
            ORDER BY dia ASC
        """, params)
        rows_tempo = cursor.fetchall()
        for r in rows_tempo:
            try:
                dt_obj = datetime.strptime(r[0], "%Y-%m-%d")
                labels_tempo.append(dt_obj.strftime("%d/%m"))
            except Exception:
                labels_tempo.append(str(r[0]))
            c_d = round(r[1] or 0.0, 3)
            kwh_tempo.append(c_d)
            custos_tempo.append(round(calcular_custo(c_d, config)["total"] - config.get("cosip", 12.50), 2) if c_d > 0 else 0.0)

    # Perfil das 24 horas do dia (2-level aggregation)
    cursor.execute(f"""
        SELECT sub.hora, AVG(sub.consumo_hora) as consumo
        FROM (
            SELECT strftime('%Y-%m-%d', timestamp) as dia,
                   strftime('%H', timestamp) as hora,
                   (MAX(kwh) - MIN(kwh)) as consumo_hora
            FROM historico_consumo
            {filtro_sql}
            GROUP BY strftime('%Y-%m-%d', timestamp), strftime('%H', timestamp)
        ) sub
        GROUP BY sub.hora
        ORDER BY sub.hora ASC
    """, params)
    rows_h24 = cursor.fetchall()
    mapa_h24 = {int(r[0]): round(r[1] or 0.0, 3) for r in rows_h24 if r[0] is not None}
    horas_24_labels = [f"{h:02d}h" for h in range(24)]
    horas_24_kwh = [mapa_h24.get(h, 0.0) for h in range(24)]

    pico_val = max(horas_24_kwh) if horas_24_kwh else 0.0
    pico_hora_idx = horas_24_kwh.index(pico_val) if pico_val > 0 else None
    pico_hora_str = f"{pico_hora_idx:02d}:00 - {(pico_hora_idx+1)%24:02d}:00 ({horas_24_kwh[pico_hora_idx]:.2f} kWh)" if pico_hora_idx is not None else "Sem pico registrado"

    # Consumo por Dia da Semana (2-level aggregation)
    dias_semana_nomes = ["Domingo", "Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado"]
    cursor.execute(f"""
        SELECT sub.dia_sem, AVG(sub.consumo_dia) as consumo
        FROM (
            SELECT date(timestamp) as dia,
                   strftime('%w', timestamp) as dia_sem,
                   (MAX(kwh) - MIN(kwh)) as consumo_dia
            FROM historico_consumo
            {filtro_sql}
            GROUP BY date(timestamp)
        ) sub
        GROUP BY sub.dia_sem
    """, params)
    rows_sem = cursor.fetchall()
    mapa_sem = {int(r[0]): round(r[1] or 0.0, 3) for r in rows_sem if r[0] is not None}
    dias_semana_kwh = [mapa_sem.get(d, 0.0) for d in range(7)]

    sem_val = max(dias_semana_kwh) if dias_semana_kwh else 0.0
    dia_semana_pico_idx = dias_semana_kwh.index(sem_val) if sem_val > 0 else None
    dia_semana_pico_str = f"{dias_semana_nomes[dia_semana_pico_idx]} ({dias_semana_kwh[dia_semana_pico_idx]:.2f} kWh)" if dia_semana_pico_idx is not None else "Sem registro"

    # Dados do Ciclo em Aberto (para KPIs e tabela)
    cursor.execute("SELECT kwh FROM historico_consumo ORDER BY id DESC LIMIT 1")
    last_row = cursor.fetchone()
    leitura_ini_atual = float(config.get("leitura_inicial", 2504.0))
    leitura_fim_atual = float(last_row[0]) if last_row else leitura_ini_atual
    consumo_aberto = max(0.0, leitura_fim_atual - leitura_ini_atual)
    custos_aberto = calcular_custo(consumo_aberto, config)

    # Totais e KPIs do Período
    if periodo == "ciclo_atual":
        consumo_total_periodo = round(consumo_aberto, 2)
        custos_periodo = custos_aberto
        dias_totais = max(1, (agora.date() - dt_ini_aberto.date()).days + 1)
    elif fatura_selecionada is not None:
        consumo_total_periodo = round(fatura_selecionada["consumo_kwh"], 2)
        custos_periodo = fatura_selecionada["custos"]
        dias_totais = fatura_selecionada["dias"]
    else:
        cursor.execute(f"""
            SELECT (MAX(kwh) - MIN(kwh)) as consumo_total
            FROM historico_consumo
            {filtro_sql}
        """, params)
        row_total = cursor.fetchone()
        consumo_total_periodo = round(row_total[0] if row_total and row_total[0] else sum(kwh_tempo), 2)
        custos_periodo = calcular_custo(consumo_total_periodo, config)
        if periodo == "ano":
            dias_totais = max(1, round(sum(kwh_tempo) > 0 and 30 * len(kwh_tempo) or 1))
        else:
            dias_totais = max(1, len(labels_tempo) if periodo != "24h" else 1)

    media_diaria_kwh = round(consumo_total_periodo / dias_totais, 2)
    media_diaria_rs = round(custos_periodo["total"] / dias_totais, 2)

    # Relatório Consolidado de Faturas
    cursor.execute("SELECT id, mes_referencia, data_inicio, data_fim, leitura_inicial, leitura_final, consumo_kwh, valor_total, detalhes_json FROM faturas_historico ORDER BY id DESC")
    faturas_rows = cursor.fetchall()
    ultimo_fatura_id = faturas_rows[0][0] if faturas_rows else None
    faturas_rows_ordenadas = sorted(faturas_rows, key=lambda r: chave_ordenacao_mes_ref(r[1]), reverse=True)

    tabela_faturas = []
    for f in faturas_rows_ordenadas:
        det = json.loads(f[8]) if f[8] else {}
        dt_f_ini = parse_data_br(f[2])
        dt_f_fim = parse_data_br(f[3])
        bloqueio = calcular_bloqueio_edicao_fatura(det, f[3])
        tabela_faturas.append({
            "id": f[0],
            "tipo": "fechada",
            "mes_referencia": f[1],
            "periodo": f"{f[2]} a {f[3]}",
            "data_inicio_iso": det.get("data_inicio_ciclo_iso") or (dt_f_ini.strftime("%Y-%m-%d") if dt_f_ini else None),
            "data_fim_iso": det.get("data_fim_iso") or (dt_f_fim.strftime("%Y-%m-%d") if dt_f_fim else None),
            "leitura_inicial": float(f[4] or 0.0),
            "leitura_final": float(f[5] or 0.0),
            "consumo_kwh": float(f[6] or 0.0),
            "bruto_energia": float(det.get("bruto_energia") or 0.0),
            "bruto_bandeira": float(det.get("bruto_bandeira") or 0.0),
            "icms": float(det.get("val_icms") or 0.0),
            "pis_cofins": round(float(det.get("val_pis") or 0.0) + float(det.get("val_cofins") or 0.0), 2),
            "cosip": float(det.get("cosip") or 0.0),
            "valor_total": float(f[7] or 0.0),
            "bandeira_nome": det.get("bandeira_nome", "Bandeira Verde"),
            "status_fatura": det.get("status_fatura", "fechada"),
            "observacao": det.get("observacao", ""),
            "edicao_bloqueada": bloqueio["edicao_bloqueada"],
            "confirmada_em": bloqueio["confirmada_em"],
            "bloqueia_em": bloqueio["bloqueia_em"],
            "dias_restantes_edicao": bloqueio["dias_restantes_edicao"],
            "motivo_bloqueio": bloqueio["motivo_bloqueio"],
            "is_mais_recente": (f[0] == ultimo_fatura_id),
            "detalhes": det,
            "pdf_url": f"/gerar-pdf?fatura_id={f[0]}"
        })

    fatura_aberto = {
        "id": None,
        "tipo": "aberto",
        "mes_referencia": f"{mes_ref_aberto} (Em Aberto)",
        "periodo": f"{dt_ini_formatada} até Agora",
        "data_inicio_iso": dt_ini_aberto.strftime("%Y-%m-%d"),
        "data_fim_iso": agora.strftime("%Y-%m-%d"),
        "leitura_inicial": float(leitura_ini_atual or 0.0),
        "leitura_final": float(leitura_fim_atual or 0.0),
        "consumo_kwh": round(float(consumo_aberto or 0.0), 2),
        "bruto_energia": float(custos_aberto.get("bruto_energia") or 0.0),
        "bruto_bandeira": float(custos_aberto.get("bruto_bandeira") or 0.0),
        "icms": float(custos_aberto.get("val_icms") or 0.0),
        "pis_cofins": round(float(custos_aberto.get("val_pis") or 0.0) + float(custos_aberto.get("val_cofins") or 0.0), 2),
        "cosip": float(custos_aberto.get("cosip") or 0.0),
        "valor_total": float(custos_aberto.get("total") or 0.0),
        "bandeira_nome": custos_aberto.get("bandeira_nome", "Bandeira Verde"),
        "pdf_url": "/gerar-pdf"
    }
    tabela_faturas.insert(0, fatura_aberto)

    return {
        "periodo": periodo,
        "ciclo_info": {
            "mes_referencia": mes_ref_aberto,
            "data_inicio_iso": dt_ini_aberto.strftime("%Y-%m-%d"),
            "data_inicio_br": dt_ini_formatada,
            "data_fim_iso": agora.strftime("%Y-%m-%d"),
            "dia_fechamento": dia_fechamento,
            "periodo_descricao": periodo_descricao,
            "filtro_inicio_iso": filtro_inicio_iso,
            "filtro_fim_iso": filtro_fim_iso,
        },
        "kpis": {
            "consumo_total_kwh": consumo_total_periodo,
            "custo_total_rs": custos_periodo["total"],
            "media_diaria_kwh": media_diaria_kwh,
            "media_diaria_rs": media_diaria_rs,
            "pico_hora": pico_hora_str,
            "dia_semana_pico": dia_semana_pico_str,
            "icms_faixa": custos_periodo.get("icms_faixa", "Isento"),
            "icms_pct": custos_periodo.get("icms_pct", 0.0),
            "bandeira_nome": custos_periodo.get("bandeira_nome", "Bandeira Verde")
        },
        "grafico_tempo": {
            "labels": labels_tempo,
            "kwh": kwh_tempo,
            "custos": custos_tempo
        },
        "perfil_horario": {
            "labels": horas_24_labels,
            "kwh": horas_24_kwh
        },
        "dias_semana": {
            "labels": dias_semana_nomes,
            "kwh": dias_semana_kwh
        },
        "comparativo_mensal": {
            "labels": comparativo_ciclos["labels"],
            "kwh": comparativo_ciclos["kwh"],
            "custos": comparativo_ciclos["custos"],
            "meses_ref": comparativo_ciclos["meses_ref"],
            "tipos": comparativo_ciclos["tipos"],
        },
        "faturas": tabela_faturas
    }

