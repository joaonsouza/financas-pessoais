"""Motor consultor financeiro (somente leitura) + simulador determinístico de estratégias."""
from app.services.consultor.perfil import (
    CAMINHO_PERFIL_PADRAO,
    PISO_RESERVA_PADRAO,
    ConfigCreditoConta,
    PerfilConsultor,
    TaxasReferencia,
    abrir_sessao_ro,
    carregar_perfil,
    gerar_template_perfil,
)
from app.services.consultor.raio_x import gerar_raio_x
from app.services.consultor.simulador import (
    calcular_iof_credito,
    calcular_iof_price,
    simular_cheque_especial,
    simular_estrategias,
    simular_price,
)

__all__ = [
    "CAMINHO_PERFIL_PADRAO",
    "PISO_RESERVA_PADRAO",
    "ConfigCreditoConta",
    "PerfilConsultor",
    "TaxasReferencia",
    "abrir_sessao_ro",
    "calcular_iof_credito",
    "calcular_iof_price",
    "carregar_perfil",
    "gerar_raio_x",
    "gerar_template_perfil",
    "simular_cheque_especial",
    "simular_estrategias",
    "simular_price",
]
