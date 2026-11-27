# Metodologia Financeira — Brasil (Referência do Consultor)

## 1. Escada de prioridades (menor custo → maior custo)

Sempre atacar um déficit de caixa nesta ordem, parando assim que cobrir 100% do valor:

1. **Alavancas de custo zero**
   - Transferir saldo **Livre** sobrando em outra conta corrente própria (PIX sem custo).
   - Pausar aportes automáticos de **metas voluntárias** (`aporte_como_despesa=False`, ex.: viagem, objetivo futuro) agendados antes do pico do déficit.
   - *Atenção:* **provisões anuais** (`aporte_como_despesa=True`, como IPTU, IPVA, seguro) não entram na pausa automática; só sugerir adiamento consciente se o vencimento anual ainda estiver distante.
   - Cortar despesas variáveis de **Desejos** e assinaturas supérfluas para aumentar a sobra dos meses seguintes (não reduz faturas já fechadas).

2. **Caixinhas não-intocáveis e reserva de oportunidade** (~1% a.m. líquido de custo de oportunidade)
   - Usar reservas de oportunidade ou caixinhas de desejos/objetivos não urgentes antes de tocar na reserva de emergência ou pagar juros de 5%–15% a.m.

3. **Excedente da reserva de emergência acima do piso** (~1% a.m. líquido de custo de oportunidade)
   - Piso padrão: **R$ 6.000,00** (configurável em `data/perfil_consultor.json`).
   - Matematicamente, dinheiro rendendo ~1% a.m. líquido (CDI com IR) quase sempre vence pagar 5%–14% a.m. de juros. Usar o excedente acima do piso e montar plano de reposição mensal com a sobra futura.

4. **Crédito de menor custo sem bola de neve** (apenas sobre o saldo que ainda restar)
   - **Cheque especial curto prazo:** só faz sentido se houver receita garantida em poucos dias que **zere totalmente** o saldo negativo (especialmente dentro de dias sem juros do banco).
   - **Armadilha dos 10 dias sem juros:** na maioria dos bancos brasileiros, passar 1 dia além do limite de carência dispara cobrança **retroativa desde o 1º dia** (~8% a.m. + IOF). Nunca recomendar ficar perto do limite de carência sem margem de segurança.
   - **Parcelamento de fatura:** limitado ao valor real das faturas de cartão vencendo na janela (não cobre aluguel/PIX). Escolher o **menor prazo cuja parcela caiba na sobra mensal futura** — parcelar curto demais gera bola de neve no mês seguinte; parcelar longo demais explode o total de juros.
   - **Empréstimo pessoal / consignado:** só entra na recomendação automática se o usuário confirmar que tem linha pré-aprovada com taxa menor (`emprestimo_pessoal_disponivel: true` ou `--taxa-emprestimo`); caso contrário, exibir apenas como referência comparativa.
   - **Rotativo do cartão (~12%–15% a.m.):** evitar sempre; mostrar apenas como âncora de quanto se economiza fugindo dele.

5. **Último recurso (decisão consciente do usuário)**
   - Romper o piso de R$ 6.000 da reserva ou resgatar investimentos só deve ser cogitado quando o passo 4 gerar juros altos demais ou risco real de bola de neve.
   - Ordem menos dolorosa de resgate se extremo caso acontecer:
     1. Renda fixa com liquidez diária confirmada (evitando prejuízo de marcação a mercado).
     2. Ações brasileiras dentro da faixa de **isenção mensal de R$ 20.000 em vendas** (ou ativos com menor lucro tributável).
     3. Cripto dentro da **isenção mensal de R$ 35.000 em vendas**.
     4. Evitar resgatar títulos pré/IPCA+ com marcação a mercado negativa ou FIIs/ETFs com alto imposto (20% / 15% sem isenção).

## 2. Prioridade de pagamentos (se faltar dinheiro no dia)

Se mesmo após reorganizar o caixa houver escolha de quem pagar primeiro:
1. **Obrigações essenciais e fiscais:** moradia (aluguel/condomínio), energia/água/internet, e **DARFs** (multa diária + Selic no Sicalc).
2. **Cartão de crédito:** evitar o rotativo a todo custo (melhor parcelar formalmente a fatura do que pagar abaixo do total e cair no rotativo).
3. **Contas negociáveis:** boletos de serviços com multa baixa fixa (2% + 1% a.m. pró-rata) custam muito menos que rotativo ou cheque especial rolante — mas só se o atraso for de poucos dias e sem corte de serviço essencial.

## 3. Aperto pontual vs Déficit estrutural

- **Pontual:** a sobra mensal média dos próximos meses é positiva (ou vira positiva quando parcelas terminam em 1–3 meses). Foco em ponte de liquidez barata + plano de reposição.
- **Estrutural:** mesmo sem o pico atual, despesas fixas + variáveis médias empatam ou superam a renda. Crédito ou reserva apenas adiam o problema — é obrigatório combinar a solução imediata com cortes reais em Desejos/assinaturas.
