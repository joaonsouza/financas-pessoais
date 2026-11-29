# Finanças Mobile (Google Apps Script)

Companheiro mobile privado para conferir saldo, faturas e fazer lançamentos simples de despesas/receitas mesmo com o PC desligado.

## Como publicar (1 vez só)

1. Abra [script.google.com](https://script.google.com) logado na mesma conta Google do seu Google Drive e clique em **Novo projeto** (ex.: `Finanças Mobile`).
2. Substitua o conteúdo de `Código.gs` (`Code.gs`) pelo arquivo `mobile_gas/Code.gs`.
3. Clique em **`+` › HTML**, crie um arquivo chamado exatamente **`index`** e cole o conteúdo de `mobile_gas/index.html`.
4. Salve e clique em **Implantar › Nova implantação**:
   - Tipo: **App da Web**
   - Executar como: **Eu**
   - Quem tem acesso: **Somente eu**
5. Autorize o acesso ao Google Drive (apenas sua conta) e copie a **URL do App da Web**.
6. No celular, abra essa URL no Chrome/Safari e use **Adicionar à tela inicial** para abrir como aplicativo.

## Como sincroniza com o PC

- O app local (`financas-pessoais`) sincroniza automaticamente a cada **2 minutos** com `Z:\Meu Drive\Finanças\App\mobile\`:
  - Publica `estado.json` (somente leitura para o celular).
  - Absorve cada `fila/pendente_<uuid>.json` criado pelo celular como lançamento manual efetivado (que depois concilia automaticamente com Open Finance / OFX sem duplicar).
