"""TEST dashboard visual helpers. No transport, configuration or order processing."""
from PySide6.QtCore import Qt, QRectF, QPointF
from PySide6.QtGui import (QPainter, QPainterPath, QColor, QPen, QPixmap, QIcon,
                           QLinearGradient, QPolygonF, QFont)
from PySide6.QtWidgets import QWidget, QStyledItemDelegate, QStyleOptionViewItem, QStyle

def draw_symbol(p, kind, color):
    p.setPen(QPen(QColor(color),1.8,Qt.PenStyle.SolidLine,Qt.PenCapStyle.RoundCap,Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    def line(*coords):
        path=QPainterPath(QPointF(*coords[0]))
        for v in coords[1:]:path.lineTo(QPointF(*v))
        p.drawPath(path)
    if kind=='cube':
        line((12,2),(22,7.5),(22,18),(12,23),(2,18),(2,7.5),(12,2))
        line((2,7.5),(12,13),(22,7.5));line((12,13),(12,23))
        line((7,5),(17,10.2),(17,14))
    elif kind=='bolt':
        line((13,2),(4,14),(11,14),(10,23),(21,10),(14,10),(13,2))
    elif kind=='excel':
        p.drawRoundedRect(QRectF(3,2,18,21),2,2)
        line((12,3),(12,22));line((4,9),(20,9));line((4,15),(20,15))
    elif kind=='chart':
        for x,h in [(4,8),(10,14),(16,20)]:p.drawRoundedRect(QRectF(x,23-h,4,h),1,1)
    elif kind=='gear':
        p.drawEllipse(QRectF(7,7,10,10));p.drawEllipse(QRectF(3,3,18,18))
        for x,y,a,b in [(12,0,12,3),(12,21,12,24),(0,12,3,12),(21,12,24,12)]:line((x,y),(a,b))
    elif kind=='truck':
        p.drawRoundedRect(QRectF(2,5,13,12),1,1);line((15,9),(20,9),(23,13),(23,17),(15,17))
        p.drawEllipse(QRectF(5,15,5,5));p.drawEllipse(QRectF(17,15,5,5))
    elif kind=='percent':
        line((5,20),(19,4));p.drawEllipse(QRectF(3,3,7,7));p.drawEllipse(QRectF(14,14,7,7))
    elif kind=='search':
        p.drawEllipse(QRectF(3,3,13,13));line((14,14),(21,21))
    elif kind=='info':
        p.drawEllipse(QRectF(2,2,20,20));line((12,11),(12,17));p.drawPoint(QPointF(12,7))

def symbol_pixmap(kind,color='#65d9ff',size=24,circle=None):
    pix=QPixmap(size,size);pix.fill(Qt.GlobalColor.transparent)
    p=QPainter(pix);p.setRenderHint(QPainter.RenderHint.Antialiasing)
    if circle:
        p.setPen(Qt.PenStyle.NoPen);p.setBrush(QColor(circle));p.drawEllipse(QRectF(0,0,size,size))
        p.translate(size*.21,size*.21);p.scale(size*.58/24,size*.58/24)
    else:
        p.scale(size/24,size/24)
    draw_symbol(p,kind,color);p.end();return pix

def nav_icon(kind,color='#80c7ff'):
    return QIcon(symbol_pixmap(kind,color,24))

class SidebarArt(QWidget):
    def __init__(self,parent=None):
        super().__init__(parent);self.setMinimumHeight(105);self.setMaximumHeight(180)
    def paintEvent(self,event):
        p=QPainter(self);p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w,h=self.width(),self.height()
        light=self.palette().window().color().lightness()>150
        g=QLinearGradient(0,0,w,h);g.setColorAt(0,QColor('#eaf2ff' if light else '#102040'));g.setColorAt(1,QColor('#c5dbff' if light else '#102b60'))
        p.setPen(Qt.PenStyle.NoPen);p.setBrush(g);p.drawRoundedRect(QRectF(0,0,w,h),14,14)
        p.translate(w*.12,h*.15);p.scale(w/200,h/160)
        for x,y,s in [(57,14,65),(14,76,42),(104,86,34)]:
            for coords,c in [([(x,y),(x+s*.55,y-s*.27),(x+s*1.1,y),(x+s*.55,y+s*.28)],'#4175ca'), ([(x,y),(x+s*.55,y+s*.28),(x+s*.55,y+s),(x,y+s*.72)],'#23519a'), ([(x+s*.55,y+s*.28),(x+s*1.1,y),(x+s*1.1,y+s*.72),(x+s*.55,y+s)],'#16386d')]:
                p.setBrush(QColor(c));p.drawPolygon(QPolygonF([QPointF(a,b) for a,b in coords]))
        p.end()

class OrderBadgeDelegate(QStyledItemDelegate):
    """Paint existing cell text as pills. Selection, clipboard and model remain unchanged."""
    def paint(self,painter,option,index):
        opt=QStyleOptionViewItem(option);self.initStyleOption(opt,index)
        text=opt.text
        if not text or text=='-' or option.state & QStyle.StateFlag.State_Selected:
            super().paint(painter,option,index);return
        opt.text=''
        style=opt.widget.style() if opt.widget else None
        if style is None:
            super().paint(painter,option,index);return
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem,opt,painter,opt.widget)
        light=opt.palette.base().color().lightness()>150
        green=index.column()==3 and text in ('Picked','Outbound','Checked','Packed','Sorted')
        bg,fg,edge=(('#dcfce7','#166534','#86c99f') if green else ('#dcecff','#174b9a','#a9c6ec')) if light else (('#103e36','#8bf2bf','#21765b') if green else ('#15345e','#a3d4ff','#285a9a'))
        painter.save();painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font=QFont(opt.font);font.setPointSizeF(max(8,font.pointSizeF()));font.setWeight(QFont.Weight.DemiBold);painter.setFont(font)
        fm=painter.fontMetrics();r=QRectF(opt.rect).adjusted(6,5,-6,-5)
        width=min(r.width(),fm.horizontalAdvance(text)+20);r.setX(r.center().x()-width/2);r.setWidth(width)
        painter.setPen(QPen(QColor(edge),1));painter.setBrush(QColor(bg));painter.drawRoundedRect(r,8,8)
        painter.setPen(QColor(fg));painter.drawText(r,Qt.AlignmentFlag.AlignCenter,fm.elidedText(text,Qt.TextElideMode.ElideRight,max(0,int(width-12))))
        painter.restore()
