// Auto Trader marks for MT5 charts.
// Reads app/data from the terminal Common\Files folder and draws buy/sell arrows.
//
// Install: copy this file to  MQL5\Experts\  in the MT5 data folder, then
// compile it in MetaEditor (F7) and drag it onto a chart. Turn on
// "Allow Algo Trading" in MT5.
//
// The app writes this file:  Common\Files\auto_trader_marks.csv
// One line per trade:  symbol,side,unix_seconds,price

#property copyright "Auto Trader"
#property version   "1.00"
#property strict

input string InpFile = "auto_trader_marks.csv";
input int    InpRefreshSeconds = 2;

int OnInit()
  {
   EventSetTimer(InpRefreshSeconds);
   Redraw();
   return(INIT_SUCCEEDED);
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   ObjectsDeleteAll(0, "AT_");
   ChartRedraw();
  }

void OnTimer()
  {
   Redraw();
  }

void Redraw()
  {
   ObjectsDeleteAll(0, "AT_");
   int h = FileOpen(InpFile, FILE_READ|FILE_CSV|FILE_COMMON|FILE_ANSI, ',');
   if(h == INVALID_HANDLE)
      return;
   int n = 0;
   while(!FileIsEnding(h))
     {
      string sym = FileReadString(h);
      if(sym == "")
         break;
      string side = FileReadString(h);
      long epoch = (long)StringToInteger(FileReadString(h));
      double px = StringToDouble(FileReadString(h));
      if(sym != _Symbol)
         continue;
      if(side != "BUY" && side != "SELL")
         continue;
      datetime t = (datetime)epoch;
      int bar = iBarShift(_Symbol, PERIOD_CURRENT, t, false);
      if(bar < 0)
         continue;
      datetime bt = iTime(_Symbol, PERIOD_CURRENT, bar);
      string name = "AT_" + side + "_" + IntegerToString(n++);
      bool buy = (side == "BUY");
      double markPrice = buy ? iLow(_Symbol, PERIOD_CURRENT, bar) : iHigh(_Symbol, PERIOD_CURRENT, bar);
      if(ObjectFind(0, name) < 0)
         ObjectCreate(0, name, OBJ_ARROW, 0, bt, markPrice);
      ObjectSetInteger(0, name, OBJPROP_ARROWCODE, buy ? 233 : 234);
      ObjectSetInteger(0, name, OBJPROP_COLOR, buy ? clrLime : clrRed);
      ObjectSetInteger(0, name, OBJPROP_WIDTH, 2);
      ObjectSetInteger(0, name, OBJPROP_ANCHOR, buy ? ANCHOR_TOP : ANCHOR_BOTTOM);
      ObjectSetString(0, name, OBJPROP_TOOLTIP, side + " @ " + DoubleToString(px, _Digits));
     }
   FileClose(h);
   ChartRedraw();
  }
