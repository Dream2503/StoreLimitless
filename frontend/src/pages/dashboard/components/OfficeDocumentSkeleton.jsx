import React from "react";

const shimmer = "animate-pulse rounded-sm bg-[#d9dedb]";
const lineWidths = ["w-[92%]","w-[84%]","w-[96%]","w-[72%]","w-[88%]","w-[64%]"];

function DocumentPage({index=0}) {
    return <div
        className="relative mx-auto w-full max-w-[816px] shrink-0 overflow-hidden bg-[#fafafa] shadow-[0_8px_28px_rgba(0,0,0,0.24)]"
        style={{aspectRatio:"8.5 / 11"}}
        aria-hidden="true"
    >
        <div className="absolute inset-x-[10%] top-[9%] bottom-[8%] flex flex-col gap-[1.1%]">
            {index===0 && <div className={shimmer+" mb-[2%] h-[2.1%] w-[58%]"}/>}
            <div className={shimmer+" h-[1.25%] w-[76%]"}/>
            <div className={shimmer+" h-[0.8%] w-[94%]"}/>
            <div className={shimmer+" h-[0.8%] w-[89%]"}/>
            <div className={shimmer+" h-[0.8%] w-[96%]"}/>
            <div className={shimmer+" mt-[2%] h-[1.6%] w-[44%]"}/>
            {lineWidths.map((width,i)=><div key={i} className={shimmer+" h-[0.75%] "+width}/>)}
            <div className="mt-[3%] h-[18%] w-full border border-[#d7dcda] bg-[#eef0ef] p-[2%]">
                <div className="grid h-full grid-cols-3 gap-[2%]">
                    {[0,1,2].map(x=><div key={x} className="flex flex-col gap-[8%]"><div className={shimmer+" h-[12%] w-full"}/><div className={shimmer+" h-[8%] w-[82%]"}/><div className={shimmer+" h-[8%] w-[92%]"}/></div>)}
                </div>
            </div>
            {lineWidths.map((width,i)=><div key={"b"+i} className={shimmer+" h-[0.75%] "+width}/>)}
            <div className={shimmer+" mt-[2%] h-[1.5%] w-[38%]"}/>
            {lineWidths.slice(0,4).map((width,i)=><div key={"c"+i} className={shimmer+" h-[0.75%] "+width}/>)}
        </div>
    </div>;
}

function SlideSkeleton({index=0}) {
    return <div
        className="relative mx-auto w-full overflow-hidden rounded-[2px] border border-[#d8dedb] bg-[#f8faf9] shadow-[0_8px_28px_rgba(0,0,0,0.25)]"
        style={{width:"100%",height:"100%"}}
        aria-hidden="true"
    >
        <div className="absolute inset-[8%] flex flex-col">
            <div className={shimmer+" mb-[4%] h-[7%] w-[52%]"}/>
            <div className="flex min-h-0 flex-1 gap-[5%]">
                <div className="flex flex-1 flex-col gap-[5%] pt-[2%]">
                    {[0,1,2,3,4].map((x)=><div key={x} className={shimmer+" h-[3%] "+(["w-[94%]","w-[86%]","w-[90%]","w-[76%]","w-[83%]"][x])}/>)}
                    <div className={shimmer+" mt-[2%] h-[24%] w-[72%]"}/>
                </div>
                <div className="my-[1%] w-[34%] border border-[#d7dcda] bg-[#ecefee] p-[2%]">
                    <div className={shimmer+" h-full w-full"}/>
                </div>
            </div>
        </div>
        <span className="absolute bottom-[3%] right-[3%] text-[10px] text-[#a0aaa5]">{index+1}</span>
    </div>;
}

/** Layout-matched placeholders used before Office package parsing and while individual slides render. */
export function OfficeDocumentSkeleton({kind="docx",slideCount=3,slideWidth=16,slideHeight=9,compact=false}) {
    if(kind==="pptx") {
        const ratio=slideWidth>0&&slideHeight>0?slideWidth/slideHeight:16/9;
        return <div className="flex h-full min-h-0 w-full flex-col bg-[#111713]" role="status" aria-label="Loading PowerPoint preview" aria-busy="true">
            <div className="flex shrink-0 items-center justify-between gap-3 border-b border-[#344239] p-2">
                <div className="h-3 w-36 rounded bg-[#344239] animate-pulse"/>
                <div className="flex items-center gap-2"><div className="h-7 w-20 rounded border border-[#344239] bg-[#1a241e]"/><div className="h-7 w-16 rounded border border-[#344239] bg-[#1a241e]"/></div>
            </div>
            <div className="min-h-0 flex-1 overflow-hidden px-3 py-4 sm:px-6">
                <div className="mx-auto flex w-full max-w-[1100px] flex-col items-center gap-6">
                    {Array.from({length:Math.max(1,Math.min(5,slideCount))},(_,i)=><div key={i} className="w-full" style={{aspectRatio:ratio}}><SlideSkeleton index={i}/></div>)}
                </div>
            </div>
        </div>;
    }
    return <div className="flex h-full min-h-0 w-full flex-col bg-[#111713]" role="status" aria-label="Loading Word document preview" aria-busy="true">
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-[#344239] p-2">
            <div className="h-3 w-36 rounded bg-[#344239] animate-pulse"/>
            <div className="h-7 w-24 rounded border border-[#344239] bg-[#1a241e]"/>
        </div>
        <div className="min-h-0 flex-1 overflow-auto px-3 py-4 sm:px-6">
            <div className="mx-auto flex w-full max-w-[816px] flex-col items-center gap-6">
                {Array.from({length:compact?1:2},(_,i)=><DocumentPage key={i} index={i}/>)}
            </div>
        </div>
    </div>;
}

export function OfficeSlideSkeleton({index=0}) {
    return <SlideSkeleton index={index}/>;
}
