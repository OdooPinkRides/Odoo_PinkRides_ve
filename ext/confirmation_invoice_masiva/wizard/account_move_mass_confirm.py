# -*- coding: utf-8 -*-
import logging
import time
from odoo import api, fields, models, _

_logger = logging.getLogger(__name__)

MAX_RUN_SECONDS = 75.0
MAX_CONSECUTIVE_INFRA_ERRORS = 3
INTER_INVOICE_DELAY = 0.1


class AccountMoveMassConfirm(models.TransientModel):
    _name = 'account.move.mass.confirm'
    _description = 'Confirmación Masiva de Facturas'

    date_from = fields.Date(string='Fecha desde')
    date_to = fields.Date(string='Fecha hasta')
    partner_id = fields.Many2one('res.partner', string='Cliente')
    company_id = fields.Many2one(
        'res.company',
        string='Compañía',
        default=lambda self: self.env.company,
    )
    max_batch_size = fields.Integer(
        string='Máximo por ejecución',
        default=80,
        help='Tope de facturas a procesar por clic para evitar timeouts del navegador en Odoo.sh. '
             'Si existen más facturas pendientes, vuelva a ejecutar el asistente para continuar.',
    )
    draft_invoice_count = fields.Integer(
        string='Facturas en borrador a procesar',
        compute='_compute_draft_invoice_count',
    )

    # =========================================================================
    # [DESACTIVADO TEMPORALMENTE - Pago automático para facturas de Contado]
    # Descomentar estos campos, métodos y llamadas en action_confirm_invoices()
    # (así como el bloque en wizard/account_move_mass_confirm_views.xml)
    # si más adelante se vuelve a utilizar facturación masiva de contado.
    # =========================================================================
    # auto_register_contado_payment = fields.Boolean(
    #     string='Registrar pago automático (Contado)',
    #     default=True,
    #     help='Si una factura a contado no tiene método de pago registrado, '
    #          'se asigna automáticamente el diario y método indicados antes de confirmar.',
    # )
    # payment_journal_id = fields.Many2one(
    #     'account.journal',
    #     string='Diario de pago',
    #     domain="[('type', 'in', ('bank', 'cash')), ('company_id', '=', company_id)]",
    #     default=lambda self: self._default_payment_journal_id(),
    # )
    # payment_method_line_id = fields.Many2one(
    #     'account.payment.method.line',
    #     string='Método de pago',
    #     domain="[('journal_id', '=', payment_journal_id), ('payment_type', '=', 'inbound')]",
    #     default=lambda self: self._default_payment_method_line_id(),
    # )
    #
    # @api.model
    # def _default_payment_journal_id(self):
    #     return self.env['account.journal'].search(
    #         [('type', '=', 'bank'), ('company_id', '=', self.env.company.id)],
    #         order='sequence asc, id asc',
    #         limit=1,
    #     )
    #
    # @api.model
    # def _default_payment_method_line_id(self):
    #     journal = self._default_payment_journal_id()
    #     return journal.inbound_payment_method_line_ids[:1] if journal else False
    #
    # @api.onchange('payment_journal_id')
    # def _onchange_payment_journal_id(self):
    #     if self.payment_journal_id:
    #         self.payment_method_line_id = self.payment_journal_id.inbound_payment_method_line_ids[:1]
    #     else:
    #         self.payment_method_line_id = False
    #
    # def _ensure_contado_payment_fact(self, inv, journal_id, method_line_id):
    #     """Crea el registro en account.payment.fact para facturas de contado que aún no lo tienen."""
    #     if (
    #         inv.move_type != 'out_invoice'
    #         or getattr(inv, 'cond_fact', False) != 'cont'
    #         or inv.igtf_ids
    #     ):
    #         return self.env['account.payment.fact']
    #     pay_date = inv.invoice_date or inv.date or fields.Date.context_today(self)
    #     tasa = getattr(inv, 'tasa', 1.0) or 1.0
    #     return self.env['account.payment.fact'].create({
    #         'move_id': inv.id,
    #         'account_journal_id': journal_id,
    #         'account_payment_method_id': method_line_id,
    #         'moneda': inv.currency_id.id,
    #         'monta_a_pagar': inv.amount_total,
    #         'tasa': tasa,
    #         'fecha': pay_date,
    #     })

    def _get_target_domain(self):
        self.ensure_one()
        company = self.company_id or self.env.company
        domain = [
            ('state', '=', 'draft'),
            ('move_type', 'in', ('out_invoice', 'out_refund')),
            ('company_id', '=', company.id),
        ]
        active_ids = (
            self.env.context.get('active_ids')
            if self.env.context.get('active_model') == 'account.move'
            else None
        )
        if active_ids and not (self.date_from or self.date_to or self.partner_id):
            domain.append(('id', 'in', active_ids))
        else:
            if self.date_from:
                domain.append(('invoice_date', '>=', self.date_from))
            if self.date_to:
                domain.append(('invoice_date', '<=', self.date_to))
            if self.partner_id:
                domain.append(('partner_id', '=', self.partner_id.id))
        return domain

    @api.depends('date_from', 'date_to', 'partner_id', 'company_id')
    def _compute_draft_invoice_count(self):
        for wiz in self:
            wiz.draft_invoice_count = self.env['account.move'].search_count(wiz._get_target_domain())

    @staticmethod
    def _is_infra_error(code, reason):
        code_str = str(code or '').strip()
        reason_lower = str(reason or '').lower()
        if code_str in ('500', '502', '503', '504', 'ERR_NET'):
            return True
        infra_markers = (
            'sql server',
            'error de conexión',
            'connection',
            'timed out',
            'timeout',
            'bad gateway',
            'service unavailable',
            'gateway timeout',
        )
        return any(m in reason_lower for m in infra_markers)

    def action_confirm_invoices(self):
        self.ensure_one()

        domain = self._get_target_domain()
        invoices = self.env['account.move'].search(
            domain, order='invoice_date asc, id asc'
        )

        if not invoices:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Sin facturas'),
                    'message': _('No se encontraron facturas en estado borrador para los filtros seleccionados.'),
                    'type': 'warning',
                    'sticky': False,
                },
            }

        # [DESACTIVADO TEMPORALMENTE - Pago automático Contado]
        # auto_pay = bool(self.auto_register_contado_payment)
        # journal_id = self.payment_journal_id.id if self.payment_journal_id else False
        # method_line_id = (
        #     self.payment_method_line_id.id
        #     if self.payment_method_line_id
        #     else (
        #         self.payment_journal_id.inbound_payment_method_line_ids[:1].id
        #         if self.payment_journal_id
        #         else False
        #     )
        # )

        # Guardamos los IDs y etiquetas antes de iterar para soportar commit/rollback por factura
        all_items = [
            (inv.id, inv.partner_id.display_name or _('Sin cliente'), bool(inv.company_id.usar_fact_digi))
            for inv in invoices
        ]
        total_matching = len(all_items)
        batch_limit = self.max_batch_size if (self.max_batch_size and self.max_batch_size > 0) else total_matching
        invoice_items = all_items[:batch_limit]

        confirmed_count = 0
        processed_count = 0
        failed_details = []
        consecutive_infra_errors = 0
        paused_for_timeout = False
        start_ts = time.monotonic()

        has_digital = any(use_digital for _, _, use_digital in invoice_items)
        company_sudo = self.company_id.sudo()
        batch_lock_key = 918274000 + int(company_sudo.id or 0)
        self.env.cr.execute("SELECT pg_try_advisory_lock(%s)", (batch_lock_key,))
        if not self.env.cr.fetchone()[0]:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Confirmación masiva en curso'),
                    'message': _(
                        'Ya existe otra confirmación masiva ejecutándose para esta compañía. '
                        'Espere a que finalice antes de iniciar un nuevo lote para proteger los correlativos fiscales.'
                    ),
                    'type': 'warning',
                    'sticky': True,
                },
            }

        try:
            with company_sudo._unidigital_http_session():
                # Pre-flight: validar token y conectividad con Unidigital ANTES de tocar la 1.ª factura
                if has_digital and not company_sudo._is_unidg_token_valid():
                    company_sudo.unidg_get_token()
                    self.env.cr.commit()
                    if not company_sudo._is_unidg_token_valid():
                        err_detail = company_sudo.mensaje or _('No se pudo obtener el Token o la Serie de Unidigital.')
                        return {
                            'type': 'ir.actions.client',
                            'tag': 'display_notification',
                            'params': {
                                'title': _('Unidigital no disponible'),
                                'message': _(
                                    'Se detuvo antes de procesar ninguna factura (0 afectadas).\n'
                                    'Código %(code)s: %(msg)s',
                                    code=company_sudo.codigo or 'ERR',
                                    msg=err_detail,
                                ),
                                'type': 'danger',
                                'sticky': True,
                            },
                        }

                for idx, (inv_id, partner_name, use_digital) in enumerate(invoice_items):
                    # Tope anti-timeout de Odoo.sh (75 s): detiene limpiamente antes del límite HTTP de 120 s
                    if processed_count > 0 and (time.monotonic() - start_ts) >= MAX_RUN_SECONDS:
                        paused_for_timeout = True
                        break

                    inv = self.env['account.move'].browse(inv_id)
                    inv.invalidate_recordset(['state'])
                    if not inv.exists() or inv.state != 'draft':
                        continue

                    processed_count += 1
                    try:
                        # [DESACTIVADO TEMPORALMENTE - Pago automático Contado]
                        # created_pf = self.env['account.payment.fact']
                        # if auto_pay and journal_id and method_line_id:
                        #     created_pf = self._ensure_contado_payment_fact(inv, journal_id, method_line_id)

                        if use_digital:
                            inv.confirmar2()
                            stop_batch = False
                            stop_reason = ''
                            if inv.state == 'posted':
                                confirmed_count += 1
                                consecutive_infra_errors = 0
                            else:
                                # [DESACTIVADO TEMPORALMENTE - Pago automático Contado]
                                # if created_pf and created_pf.exists() and not created_pf.payment_id:
                                #     created_pf.unlink()
                                reason = inv.errorMessage or inv.information or _('Rechazada por Unidigital')
                                failed_details.append(f"ID {inv_id} ({partner_name}): {reason}")
                                if (
                                    'EnsureNumberCorrelativeByDocumentType' in str(reason)
                                    or 'SucursalMustBeExist' in str(reason)
                                ):
                                    stop_batch = True
                                    stop_reason = _(
                                        'Lote detenido automáticamente para proteger la correlatividad fiscal.'
                                    )
                                elif self._is_infra_error(inv.code, reason):
                                    consecutive_infra_errors += 1
                                    if consecutive_infra_errors >= MAX_CONSECUTIVE_INFRA_ERRORS:
                                        stop_batch = True
                                        stop_reason = _(
                                            'Lote detenido automáticamente tras %s errores consecutivos de servidor/conexión '
                                            'en Unidigital. Verifique la disponibilidad del servicio y vuelva a intentar.'
                                        ) % MAX_CONSECUTIVE_INFRA_ERRORS
                                else:
                                    consecutive_infra_errors = 0
                            # Persistimos inmediatamente cada factura procesada contra Unidigital
                            # para que un error posterior nunca revierta documentos ya emitidos fiscalmente.
                            self.env.cr.commit()
                            if stop_batch:
                                failed_details.append(stop_reason)
                                break
                            if INTER_INVOICE_DELAY and idx < len(invoice_items) - 1:
                                time.sleep(INTER_INVOICE_DELAY)
                        else:
                            with self.env.cr.savepoint():
                                inv.action_post()
                            confirmed_count += 1
                            self.env.cr.commit()
                    except Exception as err:
                        self.env.cr.rollback()
                        _logger.warning(
                            "Confirmación masiva: error en factura ID %s (%s): %s",
                            inv_id, partner_name, err,
                        )
                        failed_details.append(f"ID {inv_id} ({partner_name}): {err}")
                        if self._is_infra_error('', err):
                            consecutive_infra_errors += 1
                            if consecutive_infra_errors >= MAX_CONSECUTIVE_INFRA_ERRORS:
                                failed_details.append(
                                    _(
                                        'Lote detenido automáticamente tras %s errores consecutivos de conexión '
                                        'con Unidigital.'
                                    ) % MAX_CONSECUTIVE_INFRA_ERRORS
                                )
                                break
                        else:
                            consecutive_infra_errors = 0
        finally:
            try:
                self.env.cr.execute("SELECT pg_advisory_unlock(%s)", (batch_lock_key,))
            except Exception:
                self.env.cr.rollback()
                self.env.cr.execute("SELECT pg_advisory_unlock(%s)", (batch_lock_key,))

        elapsed = time.monotonic() - start_ts
        remaining_count = max(total_matching - confirmed_count, 0)

        if failed_details:
            preview_errors = '\n'.join(failed_details[:5])
            extra = (
                f"\n... y {len(failed_details) - 5} observación(es) más (ver log del servidor)."
                if len(failed_details) > 5
                else ''
            )
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Confirmación masiva con observaciones'),
                    'message': _(
                        'Confirmadas: %(ok)s | Con error: %(err)s | Pendientes: %(rem)s (%(sec).1f s).\n'
                        '%(details)s%(extra)s',
                        ok=confirmed_count,
                        err=len([d for d in failed_details if d.startswith('ID ')]),
                        rem=remaining_count,
                        sec=elapsed,
                        details=preview_errors,
                        extra=extra,
                    ),
                    'type': 'warning',
                    'sticky': True,
                },
            }

        if paused_for_timeout or total_matching > len(invoice_items):
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Tanda completada — Quedan facturas pendientes'),
                    'message': _(
                        'Confirmadas %(ok)s de %(tot)s facturas en %(sec).1f s. '
                        'Quedan %(rem)s en borrador: vuelva a pulsar "Confirmar Facturas" para continuar.',
                        ok=confirmed_count,
                        tot=total_matching,
                        sec=elapsed,
                        rem=remaining_count,
                    ),
                    'type': 'info',
                    'sticky': True,
                },
            }

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Éxito'),
                'message': _(
                    'Se confirmaron y enviaron %(ok)s facturas correctamente en %(sec).1f s.',
                    ok=confirmed_count,
                    sec=elapsed,
                ),
                'type': 'success',
                'sticky': False,
            },
        }