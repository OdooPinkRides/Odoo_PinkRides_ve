# -*- coding: utf-8 -*-

import base64
from contextlib import contextmanager
import hashlib
import json
import logging
import threading
import time
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)
_unidigital_tls = threading.local()


class ResCompany(models.Model):
    _inherit = "res.company"

    # --- CAMPOS DE CONFIGURACIÓN DE UNIDIGITAL ---
    usar_fact_digi = fields.Boolean(default=False)
    unidg_environment = fields.Selection([
        ('demo', 'DEMO'),
        ('prod', 'PRODUCCIÓN'),
    ], string='Ambiente Unidigital', default='demo', required=True)

    # Campos para las credenciales de la Imprenta Digital
    enpoint = fields.Char(string="Endpoint autenticación", copy=False, default="/user/login")
    url = fields.Char(string="URL Base API", copy=False, default='https://qa.unidigital.global/digitalinvoice-core')
    unidg_api_user = fields.Char(string='Usuario API', default="siliconvalleyvzla@unidigital.global")
    unidg_api_password = fields.Char(string='Clave API', default="1VTYmLZs0,cKt8;1J67#")
    
    # Campo para almacenar el token JWT y respuestas
    unidg_jwt_token = fields.Char(string='Token JWT Actual', readonly=True, copy=False)
    unidg_token_expiry = fields.Char(string='Vigencia del Token', readonly=True, copy=False)
    codigo = fields.Char(readonly=True, copy=False)
    mensaje = fields.Char(readonly=True, copy=False)

    enpoint_emision = fields.Char(string="Endpoint Emisión", copy=False, default='/documents/createandapprove')
    endpoint_pdf_doc = fields.Char(string="Endpoint vista Documentos", default="/documents/view")
    enpoint_ultimo_doc = fields.Char(string="Endpoint Último Documento", copy=False)
    seriestrongid = fields.Char(string="SerieStrOngid",copy=False,readonly=True) 
    sucursal_strong_id = fields.Char(string="SucursalStrongId",copy=False, default="81e836fe-eff1-4ca7-bcfd-5f079a44a503")

    def write(self, vals):
        cred_fields = {'url', 'enpoint', 'unidg_api_user', 'unidg_api_password', 'unidg_environment'}
        if cred_fields.intersection(vals) and 'unidg_jwt_token' not in vals:
            vals = dict(vals, unidg_jwt_token=False, seriestrongid=False)
        return super().write(vals)

    @contextmanager
    def _unidigital_http_session(self):
        """Reutiliza una conexión TCP/TLS Keep-Alive (requests.Session) por lote."""
        existing = getattr(_unidigital_tls, 'session', None)
        if existing is not None:
            yield existing
            return
        session = requests.Session()
        _unidigital_tls.session = session
        try:
            yield session
        finally:
            _unidigital_tls.session = None
            session.close()

    def _get_unidigital_http_client(self):
        return getattr(_unidigital_tls, 'session', None) or requests

    def _is_unidg_token_valid(self, margin_seconds=300):
        """Verifica localmente si el JWT almacenado + SerieStrongId siguen vigentes."""
        self.ensure_one()
        token = (self.unidg_jwt_token or '').strip()
        if not token or not self.seriestrongid:
            return False
        parts = token.split('.')
        if len(parts) != 3:
            return False
        try:
            b64 = parts[1].replace('-', '+').replace('_', '/')
            b64 += '=' * (-len(b64) % 4)
            payload = json.loads(base64.b64decode(b64).decode('utf-8'))
            exp = payload.get('exp')
            if not exp:
                return False
            return (time.time() + margin_seconds) < float(exp)
        except Exception:
            return False

    def unidg_ensure_token(self, force=False):
        """Obtiene o reutiliza un token JWT vigente sin hacer login repetido por factura."""
        for company in self.sudo():
            if not force and company._is_unidg_token_valid():
                continue
            company.unidg_get_token()

    def unidg_get_token(self):
        """Genera el hash SHA-512 de la contraseña y solicita el Token JWT + SerieStrongId a Unidigital."""
        http_client = self._get_unidigital_http_client()
        for company in self.sudo():
            if not company.url or not company.enpoint or not company.unidg_api_user or not company.unidg_api_password:
                raise UserError(_("Por favor, complete todas las credenciales antes de validar el token."))

            base_url = company.url.strip().rstrip('/')
            endpoint = company.enpoint.strip()
            if not endpoint.startswith('/'):
                endpoint = '/' + endpoint
            full_url = f"{base_url}{endpoint}"

            raw_password = company.unidg_api_password.encode('utf-8')
            password_sha512 = hashlib.sha512(raw_password).hexdigest()

            payload = {
                "username": company.unidg_api_user.strip(),
                "password": password_sha512
            }
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json"
            }

            try:
                _logger.info("Unidigital: Peticion de Login a %s", full_url)
                response = http_client.post(full_url, data=json.dumps(payload), headers=headers, timeout=15)
                
                company.codigo = str(response.status_code)

                if response.status_code in (200, 201):
                    res_data = response.json()
                    
                    token = res_data.get("accessToken") or res_data.get("token")
                    
                    # Extraer el strongId del primer elemento de "series"
                    series = res_data.get("series", [])
                    strong_id = False
                    if series and isinstance(series, list) and len(series) > 0:
                        strong_id = series[0].get("strongId")
                    
                    if token:
                        company.unidg_jwt_token = token
                        company.seriestrongid = strong_id
                        company.mensaje = _("Conexión Exitosa. Token y Serie cargados correctamente.")
                        _logger.info("Unidigital: Token y SerieStrongId actualizados exitosamente.")
                    else:
                        company.mensaje = _("Respuesta exitosa pero no se encontró 'accessToken'.")
                else:
                    company.unidg_jwt_token = False
                    company.seriestrongid = False
                    company.mensaje = f"Error {response.status_code}: {response.text}"

            except requests.exceptions.RequestException as e:
                company.codigo = "ERR_NET"
                company.unidg_jwt_token = False
                company.seriestrongid = False
                company.mensaje = f"Error de conexión: {str(e)}"

    def limpia(self):
        """Limpia los campos de estado y token."""
        for company in self:
            company.codigo = ''
            company.mensaje = ''
            company.unidg_jwt_token = ''
            company.unidg_token_expiry = ''
            company.seriestrongid = ''