from __future__ import annotations

import copy
import math
import typing
import xml.dom.minidom
from decimal import Decimal

from nornir_shared import files, prettyoutput


def _FindValueAtPercentile(Bins, Percentile, BinWidth, BinMinValue):
    '''The value at a percentile, interpolating within the bin it falls in.

    Returns BinMinValue when there is nothing to measure.  Callers use this to
    mean "no information": AutoLevel then reports the full intensity range,
    which is the safe leveling for a blank tile.
    '''
    if len(Bins) == 0:
        return BinMinValue

    NumValues = sum(Bins)
    if NumValues <= 0:
        # A blank tile (every bin empty) used to divide by the empty cutoff bin
        # and raise ZeroDivisionError out of AutoLevel and Median.
        return BinMinValue

    CutoffCount = float(NumValues) * Percentile

    Count = 0
    iCutoffBin = 0

    # OK, find the index where the cutoff occurs
    for i in range(0, len(Bins)):
        Count += Bins[i]
        iCutoffBin = i
        if Count > CutoffCount:
            break

    if Bins[iCutoffBin] <= 0:
        # The loop ran off the end without passing the cutoff, so the percentile
        # sits beyond the last sample -- Percentile=1.0, or any percentile when
        # the histogram has trailing empty bins.  Report the top of the last
        # populated bin instead of dividing by this empty one.
        for i in range(len(Bins) - 1, -1, -1):
            if Bins[i] > 0:
                return (i * BinWidth) + BinWidth + BinMinValue

        return BinMinValue

    # OK, find where inside the bin the cutoff occurs
    StartingCount = Count - Bins[iCutoffBin]

    IntrabinPercentile = float(CutoffCount - StartingCount) / float(Bins[iCutoffBin])

    # Calculate the value
    BaseValue = iCutoffBin * BinWidth

    ActualValue = BaseValue + (BinWidth * IntrabinPercentile) + BinMinValue

    return ActualValue


class Histogram(object):

    def __init__(self):
        self.MinValue = float('NaN')
        self.MaxValue = 0
        self.NumBins = 0
        self.NumSamples = 0

        # True when the binned samples are integers, as all Nornir image
        # intensities are.  A bin then holds the integers
        # [start, start + BinWidth - 1], whose representative value is
        # start + (BinWidth-1)/2, not the continuous midpoint start + BinWidth/2.
        # Statistics use the continuous midpoint when this is False.
        self.IntegerValues = True

        self.Bins = list()
        pass

    def __str__(self):
        s = 'Histogram\n'
        s += 'NumBins: ' + str(self.NumBins) + '\n'
        s += 'NumSamples: ' + str(self.NumSamples) + '\n'
        s += 'MinValue: ' + str(self.MinValue) + '\n'
        s += 'MaxValue: ' + str(self.MaxValue) + '\n'
        #       s += 'Bin Values: ' + str(self.Bins) + '\n'
        return s

    def __getstate__(self):
        save = {'MinValue': self.MinValue, 'MaxValue': self.MaxValue, 'NumBins': self.NumBins,
                'NumSamples': self.NumSamples, 'Bins': self.Bins,
                'IntegerValues': self.IntegerValues}
        return save

    def __setstate__(self, state):
        # Pickles written before IntegerValues existed hold integer samples.
        self.IntegerValues = True
        self.__dict__.update(state)

    @classmethod
    def Init(cls, minVal, maxVal, numBins=None, binVals=None, integerValues: bool = True):
        obj = Histogram()
        obj.IntegerValues = integerValues

        if numBins is None:
            # Add one for being zero based
            obj.NumBins = (maxVal + 1) - minVal
            obj.NumBins = int(obj.NumBins)
        else:
            numBins = int(math.ceil(numBins))
            if binVals is not None:
                assert (len(binVals) == numBins)

            obj.NumBins = numBins

        obj.MinValue = minVal
        obj.MaxValue = maxVal

        if binVals is None:
            obj.Bins = [0] * obj.NumBins
            obj.NumSamples = 0
        else:
            obj.Bins = binVals
            obj.NumSamples = sum(binVals)
            obj.NumBins = len(binVals)

        return obj

    @staticmethod
    def FromArray(hist_array: typing.Sequence[float], minValue: float, binSize: float,
                  integerValues: bool = True) -> Histogram:
        obj = Histogram()
        obj.IntegerValues = integerValues

        obj.NumBins = len(hist_array)
        obj.Bins = list(hist_array)
        obj.MinValue = minValue
        # Integer histograms name the last value the top bin holds (see BinWidth); continuous ones its upper edge.
        obj.MaxValue = (minValue + (binSize * obj.NumBins)) - (1 if integerValues else 0)
        obj.NumSamples = sum(hist_array)
        return obj

    @staticmethod
    def FromXML(xml_input: str | xml.dom.minidom.Document) -> Histogram | None:
        obj = Histogram()

        if isinstance(xml_input, str):
            xmlDoc = xml.dom.minidom.parseString(xml_input)
        else:
            xmlDoc = xml_input
        # else:
        # raise InvalidOperation("xml parameter was not a string or XML minidom object")

        Elems = xmlDoc.getElementsByTagName('Histogram')
        if len(Elems) != 1:
            prettyoutput.Log("Histogram tag not found in histogram XML")
            return

        HistogramElem = Elems[0]

        if HistogramElem.hasAttribute('NumBins'):
            obj.NumBins = int(HistogramElem.getAttribute('NumBins'))

        if HistogramElem.hasAttribute('NumSamples'):
            obj.NumSamples = int(HistogramElem.getAttribute('NumSamples'))

        if HistogramElem.hasAttribute('MinValue'):
            obj.MinValue = float(HistogramElem.getAttribute('MinValue'))

        if HistogramElem.hasAttribute('MaxValue'):
            obj.MaxValue = float(HistogramElem.getAttribute('MaxValue'))

        # Absent in histograms written before this attribute existed; those hold
        # integer image intensities.
        if HistogramElem.hasAttribute('IntegerValues'):
            obj.IntegerValues = HistogramElem.getAttribute('IntegerValues').lower() == 'true'

        ChannelElems = HistogramElem.getElementsByTagName('Channel')

        if len(ChannelElems) == 0:
            prettyoutput.Log("No channel element found in histogram")
            return

        ChannelElem = ChannelElems[0]

        BinNode = ChannelElem.firstChild
        BinString = BinNode.data  # type: ignore[union-attr]

        BinStrings = BinString.split()

        obj.Bins = list()

        for i in range(0, len(BinStrings)):
            obj.Bins.append(int(BinStrings[i]))

        if len(obj.Bins) != obj.NumBins:
            prettyoutput.Log("ERROR: obj.Bins != obj.NumBins")
            prettyoutput.Log(str(obj))
            return

        return obj

    @staticmethod
    def Load(filename: str) -> Histogram | None:
        try:
            xml_str = xml.dom.minidom.parse(filename)
            return Histogram.FromXML(xml_str)
        except FileNotFoundError:
            prettyoutput.Log(f"Mosaic file not found: {filename}")
            return None

    @property
    def BinWidth(self) -> float:
        """Width of one bin.

        Integer histograms span the integers MinValue..MaxValue inclusive, so the range is one wider than
        MaxValue - MinValue. Continuous (IntegerValues False) histograms span [MinValue, MaxValue]: adding one there
        made the warp-angle histogram, 120 bins over 0..pi/12 radians, cover 0..1.26 radians instead.
        """
        if not self.IntegerValues:
            return float(self.MaxValue - self.MinValue) / float(self.NumBins)
        return float((self.MaxValue + 1) - self.MinValue) / float(self.NumBins)

    def _MinMaxBinIndicies(self, minVal: float | None = None, maxVal: float | None = None) -> tuple[int, int, float]:
        '''Returns (iMin, iMax, MinBinValue) for a pair of minVal, maxVals.

        iMax is an **exclusive** upper bound, matching how every caller uses it
        (``Bins[iMin:iMax]`` and ``range(iMin, iMax)``).

        This previously returned ``NumBins - 1`` by default and
        ``MapIntensityToBin(maxVal)`` when given a maximum, so the top bin -- and
        the bin holding maxVal -- were silently dropped from every statistic.
        With saturated data that is severe: 100k counts in the top bin against
        150 elsewhere reported a mean of 120 instead of 248, and PeakValue missed
        the peak entirely.
        '''

        AdjustedMin = self.MinValue

        iMin = 0
        if minVal is not None:
            iMin = self.MapIntensityToBin(minVal)
            AdjustedMin = minVal

        iMax = self.NumBins
        if maxVal is not None:
            # +1 so the bin containing maxVal is included in the range.
            iMax = self.MapIntensityToBin(maxVal) + 1

        return iMin, iMax, AdjustedMin

    def BinRepresentativeValue(self, iBin: int) -> float:
        '''The value standing in for every sample in a bin, for statistics.

        For integer samples the bin holds [start, start + BinWidth - 1], whose
        mean is ``start + (BinWidth-1)/2``.  Using the continuous midpoint
        ``start + BinWidth/2`` instead biases every statistic half a gray level
        high, which for the common BinWidth of 1 means reporting 64.5 for a bin
        that can only ever contain the value 64.
        '''
        if self.IntegerValues and self.BinWidth >= 1:
            return self.BinValue(iBin) + ((self.BinWidth - 1.0) / 2.0)

        return self.BinValue(iBin, fraction=0.5)

    def Median(self, minVal: float | None = None, maxVal: float | None = None) -> float:
        '''The value at the 50th percentile.

        Unlike :meth:`Mean` and :meth:`PeakValue`, this interpolates continuously
        within the bin holding the percentile and so is not integer-aware: for
        uniform integer samples it can land on a bin boundary and sit half a bin
        above the true discrete median.  The interpolation is shared with
        :meth:`AutoLevel`, so it is left alone deliberately rather than made
        integer-aware here.
        '''

        (iMin, iMax, AdjustedMin) = self._MinMaxBinIndicies(minVal, maxVal)

        MedianValue = _FindValueAtPercentile(self.Bins[iMin:iMax], 0.5, self.BinWidth, AdjustedMin)
        return MedianValue

    def BinValue(self, iBin: int, fraction: float = 0.0) -> float:
        '''
        :param int iBin: Bin number
        :param float fraction: Fraction within bin to return value for, defaults to minimum possible value
        :return: The value of the bin
        '''
        assert (fraction >= 0.0)
        assert (fraction <= 1.0)
        return (iBin * self.BinWidth) + (fraction * self.BinWidth) + self.MinValue

    def MinNonEmptyBin(self) -> int | None:
        '''
        :returns: The index of the lowest valued bin that contains a non-zero value, or None if all bins are empty
        '''
        # Remove empty buckets from the high-end of the histogram
        for i, count in enumerate(self.Bins):
            if count > 0:
                return i

        return None

    def MaxNonEmptyBin(self) -> int | None:
        '''
        :returns: The index of the highest valued bin that contains a non-zero value, or None if all bins are empty
        '''
        # Remove empty buckets from the high-end of the histogram
        for i in range(len(self.Bins) - 1, -1, -1):
            if self.Bins[i] > 0:
                return i

        return None

    def Mean(self, minVal=None, maxVal=None) -> float | None:

        iBin = 0
        maxBin = 0
        _sum = Decimal()
        totalcount = Decimal()

        (iMin, iMax, AdjustedMin) = self._MinMaxBinIndicies(minVal, maxVal)

        for ibin in range(iMin, iMax):
            bincount = self.Bins[ibin]
            _sum += Decimal(bincount * self.BinRepresentativeValue(ibin))
            totalcount += bincount

        if totalcount == 0:
            return None  # type: ignore[return-value]

        return float(_sum) / float(totalcount)

    def PeakValue(self, minVal: float | None = None, maxVal: float | None = None) -> float | None:

        maxBin = 0
        (iMin, iMax, AdjustedMin) = self._MinMaxBinIndicies(minVal, maxVal)

        PeakList = []

        for ibin in range(iMin, iMax):
            bincount = self.Bins[ibin]
            if maxBin < bincount:
                maxBin = bincount
                PeakList = [self.BinRepresentativeValue(ibin)]
            elif maxBin == bincount:
                PeakList.append(self.BinRepresentativeValue(ibin))

        if maxBin <= 0:
            # Every bin in range is empty, so they all tie at zero and PeakList
            # collects the whole range -- which reported a confident midpoint
            # intensity for a blank tile.  Mean already returns None here.
            return None

        if len(PeakList) == 0:
            return None

        return math.fsum(PeakList) / float(len(PeakList))

    def GammaAtValue(self, val, minVal=None, maxVal=None) -> float:
        '''Return the gamma value required to set target value to 0.5 in a leveled value'''
        if not isinstance(val, float):
            val = float(val)

        percentile = float(val) / float(self.MaxValue)
        if not (minVal is None and maxVal is None):
            assert minVal is not None and maxVal is not None
            percentile = (float(val) - float(minVal)) / (float(maxVal) - float(minVal))

        assert (percentile >= 0.0)
        Gamma = math.log(percentile) / math.log(0.5)
        return Gamma

    def AutoLevel(self, MinCutoff: float | None = None, MaxCutoff: float | None = None) -> tuple[float, float]:
        '''Autolevel returns the value at the specified percentile.
           If none is passed either min or max value is returned
           If the percentile falls within the center of a bin we use a linear approximation to estimate the value'''

        # MinCutoffCount = None
        # MaxCutoffCount = None

        # iMaxBin = 0
        # iMinBin = 0

        MinCutoffValue = self.MinValue
        MaxCutoffValue = self.MaxValue

        if MinCutoff is not None:
            assert (isinstance(MinCutoff, float))
            # MinCutoffCount = float(MinCutoff) * float(self.NumSamples)
            MinCutoffValue = _FindValueAtPercentile(Bins=self.Bins, Percentile=MinCutoff, BinWidth=self.BinWidth,
                                                    BinMinValue=self.MinValue)

        if MaxCutoff is not None:
            assert (isinstance(MaxCutoff, float))
            # MaxCutoffCount = float(MaxCutoff) * float(self.NumSamples)
            ReversedBins = list(copy.copy(self.Bins))
            ReversedBins.reverse()
            CutoffValue = _FindValueAtPercentile(Bins=ReversedBins, Percentile=MaxCutoff, BinWidth=self.BinWidth,
                                                 BinMinValue=0)
            MaxCutoffValue = self.MaxValue - CutoffValue

        #
        #        if not MinCutoff is None:
        #            MinCutoffCount = float(MinCutoff) * float(self.NumSamples)
        #            Count = 0
        #            for i in range(0, self.NumBins):
        #                Count += self.Bins[i]
        #                iMinBin = i
        #                if(Count > MinCutoffCount):
        #                    break
        #
        #            MinCutoffValue = self.(float(iMinBin) * self.BinWidth) + float(self.MinValue)
        #
        #        if not MaxCutoff is None:
        #            MaxCutoffCount = float(MaxCutoff) * float(self.NumSamples)
        #            Count = 0
        #        #    prettyoutput.Log(range(self.NumBins - 1, 0,-1))
        #            for i in range(self.NumBins - 1, 0,-1):
        #                Count += self.Bins[i]
        #                iMaxBin = i
        #                if(Count > MaxCutoffCount):
        #                    break
        #
        #            MaxCutoffValue = (float(iMaxBin) * self.BinWidth) + (self.BinWidth-1) + float(self.MinValue)

        # prettyoutput.Log("MinValue: " + str(self.MinValue) + " MaxValue: " + str(self.MaxValue) + " StepSize: " + str(self.BinWidth()))
        # prettyoutput.Log("iBins: " + str(iMinBin) + " " + str(iMaxBin))

        # An intensity outside the histogram's own range is not a meaningful
        # cutoff.  Extreme percentiles can produce one -- MaxCutoff=1.0 trims
        # every sample, and MaxValue - CutoffValue then goes negative.
        #
        # Overlapping cutoffs can still return MinCutoffValue > MaxCutoffValue.
        # That is left alone: it means the caller asked for a window with no
        # dynamic range left, and hiding it would mask the caller's error.
        MinCutoffValue = min(max(MinCutoffValue, self.MinValue), self.MaxValue)
        MaxCutoffValue = min(max(MaxCutoffValue, self.MinValue), self.MaxValue)

        return MinCutoffValue, MaxCutoffValue

    def IncrementBin(self, intensity: float, count: int):
        '''Adds count to the bin that the intensity maps to'''
        iTargetBin = self.MapIntensityToBin(intensity)
        self.Bins[iTargetBin] = self.Bins[iTargetBin] + count
        self.NumSamples = self.NumSamples + count

    def AddHistogram(self, h: Histogram):
        bins = None
        if isinstance(h, Histogram):
            assert (h.MinValue == self.MinValue)
            assert (h.BinWidth == self.BinWidth)
            assert (len(h.Bins) == len(self.Bins))
            bins = h.Bins
        else:  # Otherwise assume an iterator
            assert (len(self.Bins) == len(h))
            bins = h

        for i, count in enumerate(bins):
            self.Bins[i] = self.Bins[i] + count
            self.NumSamples = self.NumSamples + count

    def __mapaddfunc(self, value):
        self.Bins[self.MapIntensityToBin(value)] += 1

    def Add(self, values: list[float]):
        '''Add a list of individual values to the histogram'''

        for v in values:
            self.__mapaddfunc(v)

        #         for val in values:
        #             iTargetBin = self.MapIntensityToBin(val)
        #             self.Bins[iTargetBin] = self.Bins[iTargetBin] + 1

        self.NumSamples += len(values)

        # prettyoutput.Log(str(self))

    def MapIntensityToBin(self, val: float) -> int:
        iBin = int(math.floor((val - self.MinValue) / self.BinWidth))

        if iBin < 0:
            iBin = 0
        elif iBin >= self.NumBins:
            iBin = self.NumBins - 1

        return iBin

    def BinsToString(self) -> str:

        binsString = ''
        for binVal in self.Bins:
            binsString = binsString + '\t' + str(int(binVal))

        return binsString

    @classmethod
    def Trim(cls, hObj):
        '''Remove leading and trailing empty buckets from the histogram'''

        hNew = cls.TryRemoveMaxValueOutlier(hObj, TrimOnly=True)
        if hNew is not None:
            hObj = hNew

        hNew = cls.TryRemoveMinValueOutlier(hObj, TrimOnly=True)
        if hNew is not None:
            hObj = hNew

        return hObj

    @staticmethod
    def TryRemoveMaxValueOutlier(hObj, TrimOnly=False):
        '''
        This functions checks the maximum value bucket of the histogram and the second to last histogram bucket.  If the 2nd to last is zero and the last is non-zero
        the last bucket is removed, all zeros from the last data value are removed, and a new histogram is returned.
        
        If the last bucket is zero then it is also removed  
        '''

        outlier_cutoff = math.ceil(hObj.NumSamples / 10000.0)
        if outlier_cutoff < 2:
            outlier_cutoff = 2

        def _max_outlier_flags(hist) -> tuple[bool, bool]:
            if len(hist.Bins) < 2:
                return False, False
            has_outlier = ((0 < hist.Bins[-1] < outlier_cutoff) and hist.Bins[-2] == 0) and not TrimOnly
            trimmable = hist.Bins[-1] == 0
            return has_outlier, trimmable

        HasOutlier, Trimmable = _max_outlier_flags(hObj)
        if not HasOutlier and not Trimmable:
            return hObj

        while HasOutlier or Trimmable:
            # Last non-zero bin at or before index len-2 (we always drop the trailing empty/outlier).
            trim_to: int | None = None
            for i in range(len(hObj.Bins) - 2, -1, -1):
                if hObj.Bins[i] > 0:
                    trim_to = i
                    break

            if trim_to is None:
                # No positive mass remains below the last bin — stop to avoid an infinite loop.
                return hObj

            newBins = hObj.Bins[0:trim_to + 1]
            hObj = Histogram.FromArray(newBins, hObj.MinValue, hObj.BinWidth, integerValues=hObj.IntegerValues)
            HasOutlier, Trimmable = _max_outlier_flags(hObj)

        return hObj

    @staticmethod
    def TryRemoveMinValueOutlier(hObj, TrimOnly=False):
        '''
        This functions checks the minimum value bucket of the histogram and the second bucket.  If the 2nd is zero and the first is non-zero
        the first bucket is removed, all zero buckets beyond the first bucket are removed, and a new histogram is returned.
          
        If the first bucket is zero then it is also removed
        '''

        outlier_cutoff = math.ceil(hObj.NumSamples / 100000.0)
        if outlier_cutoff < 2:
            outlier_cutoff = 2

        def _min_outlier_flags(hist) -> tuple[bool, bool]:
            if len(hist.Bins) < 2:
                return False, False
            has_outlier = ((0 < hist.Bins[0] < outlier_cutoff) and hist.Bins[1] == 0) and not TrimOnly
            trimmable = hist.Bins[0] == 0
            return has_outlier, trimmable

        HasOutlier, Trimmable = _min_outlier_flags(hObj)
        if not HasOutlier and not Trimmable:
            return hObj

        while HasOutlier or Trimmable:
            # First non-zero bin after index 0 (we always drop the leading bucket when trimming).
            trim_at: int | None = None
            for idx, count in enumerate(hObj.Bins):
                if idx == 0:
                    continue
                if count > 0:
                    trim_at = idx
                    break

            if trim_at is None:
                # Only zeros remain after the first bin — stop to avoid an infinite loop.
                return hObj

            newBins = hObj.Bins[trim_at:]
            hObj = Histogram.FromArray(newBins, hObj.BinValue(trim_at), hObj.BinWidth,
                                       integerValues=hObj.IntegerValues)
            HasOutlier, Trimmable = _min_outlier_flags(hObj)

        return hObj

    def XAxis_Extrema_Using_Threshold(self, max_height: float) -> tuple[float, float]:
        """
        This function helps with plotting.  It returns the min/max VISIBLE values for a given vertical resolution.
        So if we have 500 pixels in an image any bin with a count < 1/500 the bin with the highest count is considered
        empty.
        :return:
        """

        max_val = max(self.Bins)
        cutoff = max_val / max_height

        min_index = 0
        for min_index in range(0, self.NumBins):
            if self.Bins[min_index] >= cutoff:
                break

        for max_index in range(self.NumBins - 1, -1, -1):
            if self.Bins[max_index] >= cutoff:
                break

        min_x = self.BinValue(min_index)
        max_x = self.BinValue(max_index, 1.0)

        return min_x, max_x

    def ToXML(self) -> str:
        impl = xml.dom.minidom.getDOMImplementation()

        xmlDoc = impl.createDocument(None, 'Histogram', None)

        Elems = xmlDoc.getElementsByTagName('Histogram')
        if len(Elems) != 1:
            raise RuntimeError("Expected exactly one Histogram element in XML document")

        HistogramElem = Elems[0]

        HistogramElem.setAttribute('NumBins', str(int(self.NumBins)))
        HistogramElem.setAttribute('NumSamples', str(int(self.NumSamples)))
        HistogramElem.setAttribute('MinValue', str(self.MinValue))
        HistogramElem.setAttribute('MaxValue', str(self.MaxValue))
        HistogramElem.setAttribute('IntegerValues', str(bool(self.IntegerValues)))

        ChannelElem = xmlDoc.createElement('Channel')
        binsString = self.BinsToString()
        #       prettyoutput.Log( binsString)
        channelText = xmlDoc.createTextNode(binsString)

        ChannelElem.appendChild(channelText)
        ChannelElem = HistogramElem.appendChild(ChannelElem)

        xmlStr = xmlDoc.toprettyxml()
        return xmlStr

    def Save(self, filename: str) -> None:
        """Write the histogram XML to *filename*, replacing the file whole.

        Readers trust histogram files by modification time, so the XML goes to a temporary file that is renamed
        onto *filename* only after it is completely written; a failed write leaves the previous file untouched.
        """
        xmlStr = self.ToXML()

        with files.replace_when_written(filename) as temporary, open(temporary, 'w', encoding='utf-8') as xmlFile:
            xmlFile.write(xmlStr)
