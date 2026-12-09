# -*- coding: utf-8 -*-

import json
import logging
import requests
import textwrap
import time

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.tools import html2plaintext

_logger = logging.getLogger(__name__)


class _UnidigitalRejected(Exception):
    """Señal interna para revertir el savepoint cuando Unidigital rechaza el documento."""
    pass


class AccountMove(models.Model):
    _inherit = "account.move"

    result = fields.Char(copy=False)
    hasErrors = fields.Char(copy=False)
    errorMessage = fields.Text(copy=False)
    information = fields.Char(copy=False)
    json_enviado = fields.Text(string="JSON Enviado", copy=False)
    proximo_doc = fields.Char(compute='_compute_proximo_valor')
    proximo_ctrl = fields.Char(compute='_compute_proximo_ctrl')
    code = fields.Char(copy=False, string="Codigo de respuesta del servidor api")

    usar_fact_digi = fields.Boolean(
        related='company_id.usar_fact_digi',
        string="Usar Facturación Digital",
        readonly=True,
        store=True  # Opcional: ver notas abajo
    )

    def print_digital(self):
        """
        Abre en una nueva pestaña la URL de consulta de la factura digital 
        construida a partir de la respuesta de Unidigital guardada en 'result'.
        """
        self.ensure_one()

        if not self.company_id.usar_fact_digi:
            raise UserError(_("Esta compañía no tiene habilitada la factura digital."))

        if not self.result:
            raise UserError(_("No hay un identificador de documento fiscal recibido de la imprenta digital."))

        # Limpia comillas dobles o espacios adicionales del valor guardado en self.result
        clean_result = str(self.result).strip('"\'' ).strip()

        if not clean_result:
            raise UserError(_("El código de documento fiscal no es válido."))

        # Construir la URL concatenando la compañía, el endpoint y el UUID limpio
        base_url = (self.company_id.url or '').strip()
        endpoint = (self.company_id.endpoint_pdf_doc or '').strip()
        
        # Asegura que las barras diagonales (/) no se dupliquen o falten
        if not base_url.endswith('/') and not endpoint.startswith('/'):
            target_url = f"{base_url}/{endpoint}/{clean_result}"
        else:
            target_url = f"{base_url}{endpoint}/{clean_result}"

        return {
            'type': 'ir.actions.act_url',
            'url': target_url,
            'target': 'new',
        }




    @api.onchange('journal_id')
    def _compute_proximo_valor(self):
        for rec in self:
            rec.proximo_doc = rec.journal_id.doc_sequence_number_next

    @api.onchange('journal_id')
    def _compute_proximo_ctrl(self):
        for rec in self:
            rec.proximo_ctrl = rec.journal_id.ctrl_sequence_number_next

    

    def _validate_unidigital_partner(self):
        """Valida que el cliente tenga un RIF/Cédula numérico válido antes de emitir."""
        for move in self:
            partner = move.partner_id
            vat_clean = (partner.vat or '').replace('-', '').replace(' ', '').strip().upper()
            raw_number = vat_clean[1:] if vat_clean and vat_clean[0].isalpha() else vat_clean
            digits_only = ''.join(filter(str.isdigit, raw_number))
            if not digits_only or int(digits_only) == 0:
                raise UserError(_(
                    "El cliente '%s' no tiene un RIF/Cédula válido configurado. "
                    "Actualice el campo RIF antes de confirmar la factura digital."
                ) % (partner.display_name or ''))

    def action_validate_moves_with_confirmation(self):
        """Impide publicar facturas digitales con la acción nativa 'Confirmar asientos'
        (que omite Unidigital y la asignación de correlativos fiscales)."""
        digital_sales = self.filtered(
            lambda m: m.company_id.usar_fact_digi
            and m.move_type in ('out_invoice', 'out_refund', 'out_receipt')
        )
        if digital_sales:
            raise UserError(_(
                "Esta compañía utiliza Facturación Digital (Unidigital). "
                "No se puede usar 'Confirmar asientos' para facturas de clientes.\n\n"
                "Use la acción 'Confirmar Facturas' (en el menú Acciones) "
                "o abra la factura y pulse el botón 'Confirmar'."
            ))
        return super().action_validate_moves_with_confirmation()

    def _get_max_posted_seq_number(self, journal, field_name, prefix=''):
        """Devuelve el mayor número correlativo ya publicado (state='posted')
        en el diario, como piso fiscal mínimo para restauraciones de secuencia."""
        if not journal or field_name not in ('invoice_number_next', 'invoice_number_control'):
            return 0
        self.env.cr.execute(
            f"""
            SELECT {field_name}
            FROM account_move
            WHERE journal_id = %s
              AND state = 'posted'
              AND move_type IN ('out_invoice', 'out_refund', 'out_receipt')
              AND {field_name} IS NOT NULL
              AND {field_name} <> ''
            """,
            (journal.id,),
        )
        max_num = 0
        pref = prefix or ''
        for (raw_val,) in self.env.cr.fetchall():
            val = str(raw_val or '').strip()
            if pref and val.startswith(pref):
                val = val[len(pref):]
            digits = ''.join(ch for ch in val if ch.isdigit())
            if digits:
                num = int(digits)
                if num > max_num:
                    max_num = num
        return max_num

    def _restore_standard_sequences(self, seq_doc, old_doc_next, seq_ctrl, old_ctrl_next, journal=None):
        """Restaura secuencias 'standard' (PostgreSQL nextval) con setval(..., false),
        inmune a rollback(), aplicando piso fiscal (>= max_publicado + 1) para que
        nunca pueda retroceder una secuencia a un número ya emitido."""
        items = (
            (seq_doc, old_doc_next, 'invoice_number_next'),
            (seq_ctrl, old_ctrl_next, 'invoice_number_control'),
        )
        for seq, old_val, move_field in items:
            if not seq or seq.implementation != 'standard' or not old_val:
                continue
            target_val = int(old_val)
            seq_sudo = seq.sudo()
            seq_sudo.invalidate_recordset(['number_next_actual'])
            if journal:
                max_posted = self._get_max_posted_seq_number(journal, move_field, seq_sudo.prefix or '')
                if max_posted and target_val <= max_posted:
                    _logger.warning(
                        "Unidigital: Protección correlativa evitó retroceder secuencia '%s' "
                        "a %s (máximo publicado=%s); se fija en %s.",
                        seq_sudo.name, target_val, max_posted, max_posted + 1,
                    )
                    target_val = max_posted + 1
            if seq_sudo.number_next_actual != target_val:
                pg_seq_name = 'ir_sequence_%03d' % seq_sudo.id
                self.env.cr.execute("SELECT to_regclass(%s)", (pg_seq_name,))
                if self.env.cr.fetchone()[0]:
                    self.env.cr.execute(
                        "SELECT setval(%s, %s, false)",
                        (pg_seq_name, target_val),
                    )
                    seq_sudo.invalidate_recordset(['number_next_actual'])
                else:
                    seq_sudo.write({'number_next_actual': target_val})

    def confirmar2(self):
        for rec in self:
            if not rec.company_id.usar_fact_digi:
                continue

            rec.valida_pagos_progra_contado()

            # Serializar emisión digital por diario para impedir carreras de correlativos
            # ante doble clic o múltiples pestañas simultáneas.
            lock_key = 918273000 + int(rec.journal_id.id or 0)
            self.env.cr.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

            rec.invalidate_recordset(['state', 'code', 'hasErrors'])
            if rec.state != 'draft':
                continue

            # Si el documento ya fue aprobado previamente por Unidigital,
            # solo confirmamos en Odoo sin reenviar a la imprenta digital.
            if rec.code == '200' and rec.hasErrors != 'True':
                rec.action_post()
                continue

            rec._validate_unidigital_partner()

            seq_doc = rec.journal_id.doc_sequence_id.sudo()
            seq_ctrl = rec.journal_id.ctrl_sequence_id.sudo()
            if seq_doc:
                seq_doc.invalidate_recordset(['number_next_actual'])
            if seq_ctrl:
                seq_ctrl.invalidate_recordset(['number_next_actual'])
            old_doc_next = seq_doc.number_next_actual if seq_doc else False
            old_ctrl_next = seq_ctrl.number_next_actual if seq_ctrl else False

            api_error_vals = None
            try:
                # 1) Primero validamos y confirmamos en Odoo dentro de un savepoint.
                #    Si falla cualquier validación (precio <= 0, falta impuesto, falta
                #    cuenta IGTF, pago de contado, etc.), falla aquí y JAMÁS viaja a Unidigital.
                with self.env.cr.savepoint():
                    rec.action_post()
                    # 2) Solo si Odoo validó y confirmó sin errores, enviamos a Unidigital
                    #    con el número real asignado por la secuencia.
                    rec.enviar_fact_digital()
                    if rec.code != '200' or rec.hasErrors == 'True':
                        api_error_vals = {
                            'code': rec.code,
                            'hasErrors': rec.hasErrors,
                            'result': rec.result,
                            'information': rec.information,
                            'errorMessage': rec.errorMessage,
                            'json_enviado': rec.json_enviado,
                        }
                        raise _UnidigitalRejected()
            except _UnidigitalRejected:
                rec.invalidate_recordset()
                rec._restore_standard_sequences(
                    seq_doc, old_doc_next, seq_ctrl, old_ctrl_next, journal=rec.journal_id
                )
                if api_error_vals:
                    rec.write(api_error_vals)
            except Exception:
                rec._restore_standard_sequences(
                    seq_doc, old_doc_next, seq_ctrl, old_ctrl_next, journal=rec.journal_id
                )
                raise

    def valida_pagos_progra_contado(self):
        # ELIMINAMOS la restricción que evitaba las Notas de Crédito (refund)
        if self.cond_fact == 'cont': 
            payments_to_process = self.igtf_ids.search([('move_id', '=', self.id)])
            if not payments_to_process:
                # Opcional: Para Notas de Crédito podrías querer que esto no sea obligatorio
                if self.move_type not in ('out_refund', 'in_refund'):
                    raise UserError(_('Debe registrar primero los métodos de pagos para esta factura a contado'))



    def enviar_fact_digital(self):
        """Construye y envía el JSON del documento fiscal hacia Unidigital basándose en la especificación exacta."""
        for move in self:
            company = move.company_id.sudo()

            # 1. Reutilizar Token JWT vigente (o solicitar uno nuevo si expiró/falta)
            company.unidg_ensure_token()
            if not company.unidg_jwt_token or not company.seriestrongid:
                raise UserError(_("No se pudo obtener el Token o la Serie de Unidigital."))

            # 2. Tipo de documento y Homologación de Moneda
            doc_type_mapping = {
                'out_invoice': 'FA',
                'out_refund': 'NC',
                'out_receipt': 'ND',
            }
            document_type = doc_type_mapping.get(move.move_type)
            if not document_type:
                raise UserError(_("El tipo de documento '%s' no está soportado.") % move.move_type)

            raw_currency = (move.currency_id.name or '').upper().strip()
            if raw_currency in ('VED', 'VEF', 'BS', 'BS.S', 'VES'):
                currency_code = 'VES'
                conversion_currency_code = 'USD'
            else:
                currency_code = raw_currency
                conversion_currency_code = 'VES'

            # 3. Datos del Cliente / RIF
            partner = move.partner_id
            vat_clean = (partner.vat or '').replace('-', '').replace(' ', '').strip().upper()
            fiscal_code = vat_clean[0] if vat_clean and vat_clean[0].isalpha() else 'J'
            raw_number = vat_clean[1:] if vat_clean and vat_clean[0].isalpha() else vat_clean
            
            # Solo extraer dígitos numéricos
            digits_only = ''.join(filter(str.isdigit, raw_number))
            if not digits_only or int(digits_only) == 0:
                raise UserError(_(
                    "El cliente '%s' no tiene un RIF/Cédula válido configurado. "
                    "Actualice el campo RIF antes de emitir la factura digital."
                ) % (partner.display_name or ''))

            # Para Jurídicos (J, G, C, E, etc.) la API exige exactamente 9 dígitos.
            # Se aplican ceros a la izquierda (.zfill(9)).
            if fiscal_code in ('J', 'G', 'C', 'E'):
                fiscal_registry = digits_only.zfill(9)
            else:
                fiscal_registry = digits_only

            # 4. Tasa y Fecha
            exchange_rate = getattr(move, 'tasa', 1.0) or 1.0
            emission_date = (move.invoice_date or fields.Date.today()).strftime('%Y-%m-%dT%H:%M:%S.000Z')

            # 5. Filtrar líneas válidas (excluye secciones, notas y línea sintética de IGTF)
            lines = move.invoice_line_ids.filtered(
                lambda l: l.display_type not in ('line_section', 'line_note')
                and not getattr(l, 'linea_exenta', False)
            )
            if not lines:
                raise UserError(_("La factura no contiene líneas de productos/servicios válidas para enviar."))

            details = []
            tax_base_general = 0.0
            tax_amount_general = 0.0
            tax_base_reduced = 0.0
            tax_amount_reduced = 0.0
            exempt_amount = 0.0

            for line in lines:
                line_tax = line.tax_ids[:1]
                aliquot = line_tax.aliquot if line_tax else False
                tax_rate_amount = line_tax.amount if line_tax else 0.0

                is_exempt = False
                tax_code = "G"
                tax_percent = 16

                line_subtotal = round(line.price_subtotal, 2)
                line_tax_amount = round(line.price_total - line.price_subtotal, 2)
                line_total = round(line.price_total, 2)

                if aliquot == 'exempt' or tax_rate_amount == 0:
                    is_exempt = True
                    tax_code = "E"
                    tax_percent = 0
                    exempt_amount += line_subtotal
                elif aliquot == 'reduced' or tax_rate_amount == 8:
                    tax_code = "R"
                    tax_percent = 8
                    tax_base_reduced += line_subtotal
                    tax_amount_reduced += line_tax_amount
                else:
                    tax_code = "G"
                    tax_percent = 16
                    tax_base_general += line_subtotal
                    tax_amount_general += line_tax_amount

                details.append({
                    "Description": line.name or "Producto/Servicio",
                    "Quantity": line.quantity,
                    "UnitPrice": line.price_unit,
                    "Amount": line_subtotal,
                    "TaxAmount": line_tax_amount,
                    "TaxPercent": tax_percent,
                    "TaxCode": tax_code,
                    "IsExempt": is_exempt,
                    "OperationCode": "C001",
                    "AmountPlusDiscount": line_subtotal,
                    "TotalAmount": line_total,
                    "ProductType": 1
                })

            # Redondeo de totales base del documento
            tax_base_general = round(tax_base_general, 2)
            tax_amount_general = round(tax_amount_general, 2)
            tax_base_reduced = round(tax_base_reduced, 2)
            tax_amount_reduced = round(tax_amount_reduced, 2)
            exempt_amount = round(exempt_amount, 2)

            subtotal_doc = round(tax_base_general + tax_base_reduced + exempt_amount, 2)
            taxes_doc = round(tax_amount_general + tax_amount_reduced, 2)
            total_doc = round(subtotal_doc + taxes_doc, 2)

            # =========================================================================
            # LÓGICA DE CÁLCULO DE IGTF (CONTADO VS CRÉDITO)
            # =========================================================================
            igtf_base_main = 0.0
            igtf_amount_main = 0.0
            payment_type_str = "CONTADO"

            cond_fact = getattr(move, 'cond_fact', 'cont')

            if cond_fact == 'cred':
                payment_type_str = "CREDITO"
                if currency_code == 'USD':
                    igtf_base_main = total_doc
                    igtf_amount_main = round(total_doc * 0.03, 2)
            else:
                payment_type_str = "CONTADO"
                # Buscar pagos en el modelo custom y filtrar en memoria por campo no-stored
                pagos_todos = self.env['account.payment.fact'].search([
                    ('move_id', '=', move.id)
                ])
                pagos_divisa = pagos_todos.filtered(lambda p: (getattr(p, 'porcentage', 0) or 0) > 0)

                if pagos_divisa:
                    if currency_code == 'VES':
                        # Para documento en VES, la base/monto principal del IGTF se envía en VES
                        igtf_base_main = sum(p.monta_a_pagar_bs for p in pagos_divisa)
                        igtf_amount_main = sum(p.monto_ret_bs for p in pagos_divisa)
                    else:
                        igtf_base_main = sum(p.monta_a_pagar for p in pagos_divisa)
                        igtf_amount_main = sum(p.monta_a_pagar * (p.porcentage / 100.0) for p in pagos_divisa)

            igtf_base_main = round(igtf_base_main, 2)
            igtf_amount_main = round(igtf_amount_main, 2)

            grand_total = round(total_doc + igtf_amount_main, 2)

            # =========================================================================
            # CONVERSIÓN A MONEDA SECUNDARIA
            # =========================================================================
            if currency_code == 'VES':
                exempt_conv = round(exempt_amount / exchange_rate, 2) if exchange_rate else 0.0
                tax_base_gen_conv = round(tax_base_general / exchange_rate, 2) if exchange_rate else 0.0
                tax_base_red_conv = round(tax_base_reduced / exchange_rate, 2) if exchange_rate else 0.0
                subtotal_conv = round(subtotal_doc / exchange_rate, 2) if exchange_rate else 0.0
                tax_amount_gen_conv = round(tax_amount_general / exchange_rate, 2) if exchange_rate else 0.0
                tax_amount_red_conv = round(tax_amount_reduced / exchange_rate, 2) if exchange_rate else 0.0
                total_conv = round(total_doc / exchange_rate, 2) if exchange_rate else 0.0

                igtf_base_conv = round(igtf_base_main / exchange_rate, 2) if exchange_rate else 0.0
                igtf_amount_conv = round(igtf_amount_main / exchange_rate, 2) if exchange_rate else 0.0
                grand_total_conv = round(grand_total / exchange_rate, 2) if exchange_rate else 0.0
            else:
                exempt_conv = round(exempt_amount * exchange_rate, 2)
                tax_base_gen_conv = round(tax_base_general * exchange_rate, 2)
                tax_base_red_conv = round(tax_base_reduced * exchange_rate, 2)
                subtotal_conv = round(subtotal_doc * exchange_rate, 2)
                tax_amount_gen_conv = round(tax_amount_general * exchange_rate, 2)
                tax_amount_red_conv = round(tax_amount_reduced * exchange_rate, 2)
                total_conv = round(total_doc * exchange_rate, 2)

                #igtf_base_conv = round(igtf_base_main * exchange_rate, 2)
                #igtf_amount_conv = round(igtf_amount_main * exchange_rate, 2)

                # CORRECCIÓN AQUÍ:
                # La base del IGTF en VES debe ser el Total del documento en VES
                if cond_fact == 'cred':
                    igtf_base_conv = total_conv
                    igtf_amount_conv = round(igtf_base_conv * 0.03, 2)
                else:
                    igtf_base_conv = round(igtf_base_main * exchange_rate, 2)
                    igtf_amount_conv = round(igtf_base_conv * 0.03, 2)
                
                grand_total_conv = round(grand_total * exchange_rate, 2)

            # Limpiar HTML del campo narration y dividir cada ~42 caracteres sin cortar palabras
            note1_clean = ""
            note2_clean = ""
            note3_clean = ""
            if move.narration:
                raw_note = html2plaintext(move.narration).strip()
                wrapped_lines = []
                for raw_line in raw_note.splitlines():
                    cleaned = " ".join(raw_line.split())
                    if cleaned:
                        wrapped_lines.extend(
                            textwrap.wrap(
                                cleaned,
                                width=42,
                                break_long_words=False,
                                break_on_hyphens=False,
                            )
                        )
                if len(wrapped_lines) >= 1:
                    note1_clean = wrapped_lines[0]
                if len(wrapped_lines) >= 2:
                    note2_clean = wrapped_lines[1]
                if len(wrapped_lines) >= 3:
                    note3_clean = "\n".join(wrapped_lines[2:])

            doc_num_source = getattr(move, 'invoice_number_next', False) or move.proximo_doc or "0"
            doc_num_digits = ''.join(filter(str.isdigit, str(doc_num_source)))
            doc_number = int(doc_num_digits) if doc_num_digits else 0

            # 6. Payload Final hacia Unidigital
            payload = {
                "SerieStrongId": company.seriestrongid,
                "SucursalStrongId": company.sucursal_strong_id or "81e836fe-eff1-4ca7-bcfd-5f079a44a503",
                "DocumentType": document_type,
                "Number": doc_number,
                "EmissionDateAndTime": emission_date,
                "Name": partner.name or "Cliente Generico",
                "FiscalRegistryCode": fiscal_code,
                "FiscalRegistry": fiscal_registry,
                "Address": partner.street or "Caracas, Venezuela",
                "Phone": partner.phone or partner.mobile or "02120000000",
                "EmailTo": partner.email or "api@unidigital.global",
                "PaymentType": payment_type_str,
                "Currency": currency_code,
                
                # Subtotales e Impuestos principales
                "ExemptAmount": exempt_amount,
                "TaxBase": tax_base_general,
                "TaxBaseReduced": tax_base_reduced,
                "Subtotal": subtotal_doc,
                "Discount": 0,
                "PreviousBalance": 0,
                "SubtotalPlusDiscount": subtotal_doc,

                "TaxPercent": 16,
                "TaxPercentReduced": 8,
                "TaxPercentSumptuary": 31,
                "TaxAmount": tax_amount_general,
                "TaxAmountReduced": tax_amount_reduced,
                "TaxAmountSumptuary": 0.00,
                "Taxes": taxes_doc,
                "Total": total_doc,

                # IGTF principal
                "IGTFBaseAmount": igtf_base_main,
                "IGTFAmount": igtf_amount_main,
                "IGTFPercentage": 3,
                "GrandTotal": grand_total,
                "AmountLetters": f"{grand_total:.2f} {currency_code}",

                "ConversionCurrency": conversion_currency_code,

                # Conversión / Valores secundarios (USD si la moneda es VES)
                "ExemptAmountVES": exempt_conv,
                "TaxBaseVES": tax_base_gen_conv,
                "TaxBaseReducedVES": tax_base_red_conv,
                "TaxPercentSumptuaryVES": 31,
                "SubtotalVES": subtotal_conv,
                "PreviousBalanceVES": 0,
                "DiscountVES": 0,
                "SubtotalPlusDiscountVES": subtotal_conv,

                "TaxAmountVES": tax_amount_gen_conv,
                "TaxAmountReducedVES": tax_amount_red_conv,
                "TaxAmountSumptuaryVES": 0.00,
                "TotalVES": total_conv,

                # IGTF Convertido
                "IGTFBaseAmountVES": igtf_base_conv,
                "IGTFAmountVES": igtf_amount_conv,
                "GrandTotalVES": grand_total_conv,
                "AmountLettersVES": f"{grand_total_conv:.2f} {conversion_currency_code}",

                "ExchangeRate": exchange_rate,
                "SystemReference": move.name or "",
                # El backend Voltx escribe MARCA/PLACA/VIN (≤35) en Términos y
                # Condiciones (narration); va sin el prefijo "NOTA: " y Note2 no se usa.
                "Note1": note1_clean,
                "Note2": note2_clean,
                "Note3": note3_clean,
                "Extra": {},
                "Details": details
            }

            if document_type in ('NC', 'ND'):
                origin_doc_number = move.fact_afect  #move.reversed_entry_id.proximo_doc or move.ref or "0"
                origin_number_clean = ''.join(filter(str.isdigit, str(origin_doc_number)))
                payload["AffectedDocumentNumber"] = int(origin_number_clean) if origin_number_clean else 0

            # Guardar JSON para auditoría
            move.json_enviado = json.dumps(payload, indent=4, ensure_ascii=False)

            # 7. Envío HTTP (reutilizando sesión Keep-Alive si estamos en lote masivo)
            target_url = move.company_id.url + move.company_id.enpoint_emision
            headers = {
                "Authorization": f"Bearer {company.unidg_jwt_token}",
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
            http_client = company._get_unidigital_http_client()
            payload_json = json.dumps(payload)

            try:
                _logger.info("Unidigital: Enviando documento %s a %s", move.name, target_url)

                def _send_once():
                    return http_client.post(target_url, data=payload_json, headers=headers, timeout=20)

                try:
                    response = _send_once()
                except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as net_err:
                    # La conexión no se estableció con Unidigital: es seguro reintentar 1 vez tras 2 s.
                    # (ReadTimeout NO se reintenta automáticamente para evitar duplicar un doc ya procesado).
                    _logger.warning(
                        "Unidigital: Error de conexión al emitir %s (%s); reintentando en 2s...",
                        move.name, net_err,
                    )
                    time.sleep(2.0)
                    response = _send_once()

                if response.status_code == 401:
                    _logger.info("Unidigital: Token expirado/401 al emitir %s; renovando y reintentando.", move.name)
                    company.unidg_ensure_token(force=True)
                    headers["Authorization"] = f"Bearer {company.unidg_jwt_token}"
                    response = _send_once()
                elif response.status_code in (500, 502, 503, 504):
                    resp_lower = (response.text or '').lower()
                    if 'ensurenumbercorrelative' not in resp_lower and 'duplicate' not in resp_lower:
                        _logger.warning(
                            "Unidigital: Respuesta transitoria HTTP %s al emitir %s; reintentando en 2s...",
                            response.status_code, move.name,
                        )
                        time.sleep(2.0)
                        response = _send_once()
                
                # Guarda el status code HTTP (200, 405, 500, etc.)
                http_status = response.status_code
                try:
                    res_json = response.json() if response.content else {}
                except ValueError:
                    res_json = {}
                if not isinstance(res_json, dict):
                    res_json = {}

                # Si el JSON trae su propio campo "code", lo usa; de lo contrario toma el código de estado HTTP
                move.code = str(res_json.get("code") if res_json.get("code") is not None else http_status)
                
                move.hasErrors = str(res_json.get("hasErrors", False))
                move.result = json.dumps(res_json.get("result", {}))
                move.information = json.dumps(res_json.get("information", []))

                if http_status in (200, 201) and not res_json.get("hasErrors"):
                    _logger.info("Unidigital: Documento %s procesado con éxito.", move.name)
                    move.errorMessage = ""
                else:
                    errors = res_json.get("errors", [])
                    error_msg = json.dumps(errors) if errors else response.text
                    move.errorMessage = error_msg
                    _logger.error("Unidigital Error al emitir %s: %s", move.name, error_msg)

            except requests.exceptions.RequestException as e:
                move.hasErrors = "True"
                move.code = "500"
                move.errorMessage = f"Error de conexión con la API: {str(e)}"
                _logger.error("Unidigital Excepción de Red: %s", str(e))
