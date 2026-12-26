# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Pydantic schemas for structured Google Docs reads and typed edits."""

from typing import Annotated, Any, Literal, Self, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    PositiveInt,
    RootModel,
    field_validator,
    model_validator,
)

PositiveIndex = Annotated[int, Field(ge=1)]
NonEmptyFind = Annotated[str, Field(min_length=1)]
TabId = Annotated[
    str,
    Field(min_length=1, max_length=1024, pattern=r'^[^\s\x00-\x1f\x7f]+$'),
]
RequiredRevisionId = Annotated[
    str,
    Field(min_length=1, max_length=1024, pattern=r'^[^\s\x00-\x1f\x7f]+$'),
]
SuggestionId = RequiredRevisionId
WriteMode = Literal['edit', 'suggest']
SuggestionCommentAction = Literal['resolve', 'reopen']
DocumentId = Annotated[
    str,
    Field(min_length=1, max_length=1024, pattern=r'^[^\s\x00-\x1f\x7f]+$'),
]
ColorChannel = Annotated[float, Field(ge=0, le=1)]
THUMBNAIL_MAX_BYTES = 5 * 1024 * 1024
ExportMimeType = Literal[
    'application/pdf',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.oasis.opendocument.text',
    'application/rtf',
    'text/plain',
    'application/zip',
    'application/epub+zip',
]


class GoogleModel(BaseModel):
    """Base model accepting aliases while dropping unrelated unknown metadata."""

    model_config = ConfigDict(populate_by_name=True, extra='ignore')


class Dimension(GoogleModel):
    """Point dimension from Google Docs, including zero and an unspecified unit.

    Discovery documents ``magnitude`` as a number and ``unit`` as ``PT`` or
    ``UNIT_UNSPECIFIED``. Zero is valid for an explicitly unset size.
    """

    magnitude: Annotated[float, Field(ge=0)]
    unit: Literal['PT', 'UNIT_UNSPECIFIED']


class RgbColor(GoogleModel):
    """RGB channels constrained to Google's inclusive zero-to-one range."""

    red: ColorChannel | None = None
    green: ColorChannel | None = None
    blue: ColorChannel | None = None


class Color(GoogleModel):
    """Google color payload. An absent RGB value carries no opaque color."""

    rgb_color: RgbColor | None = Field(default=None, alias='rgbColor')


class OptionalColor(GoogleModel):
    """Google optional-color wrapper used by Docs text styles.

    Discovery defines a missing ``color`` as transparent, which Docs returns as
    an empty object on named styles and cleared highlights.
    """

    color: Color | None = None


class WeightedFontFamily(GoogleModel):
    """Font family and optional CSS-style weight."""

    font_family: str = Field(min_length=1, alias='fontFamily')
    weight: Annotated[int, Field(ge=100, le=900)] | None = None

    @model_validator(mode='after')
    def require_standard_weight(self) -> Self:
        """Require font weights in Google's supported hundred increments."""
        if self.weight is not None and self.weight % 100:
            raise ValueError('weight must be a multiple of 100')
        return self


class TextStyle(GoogleModel):
    """Read codec for common Google Docs inline styles.

    Unknown Google fields are ignored so document reads stay usable when the
    API adds style keys. Write operations use ``TextStyleInput`` instead.
    """

    bold: bool | None = None
    italic: bool | None = None
    underline: bool | None = None
    strikethrough: bool | None = None
    small_caps: bool | None = Field(default=None, alias='smallCaps')
    background_color: OptionalColor | None = Field(default=None, alias='backgroundColor')
    foreground_color: OptionalColor | None = Field(default=None, alias='foregroundColor')
    font_size: Dimension | None = Field(default=None, alias='fontSize')
    weighted_font_family: WeightedFontFamily | None = Field(default=None, alias='weightedFontFamily')
    baseline_offset: Literal['NONE', 'SUPERSCRIPT', 'SUBSCRIPT', 'BASELINE_OFFSET_UNSPECIFIED'] | None = Field(
        default=None,
        alias='baselineOffset',
    )
    link: dict[str, Any] | None = None


class TextStyleInput(TextStyle):
    """Write codec that rejects unknown caller-supplied text style fields."""

    model_config = ConfigDict(populate_by_name=True, extra='forbid')


class TextRun(GoogleModel):
    """Text content and inline style from one Docs paragraph element."""

    content: str = ''
    text_style: TextStyle = Field(default_factory=TextStyle, alias='textStyle')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')
    suggested_text_style_changes: dict[str, Any] = Field(default_factory=dict, alias='suggestedTextStyleChanges')


class Person(GoogleModel):
    """Bounded Docs smart-chip person payload."""

    person_id: str = Field(alias='personId')
    person_properties: dict[str, Any] = Field(default_factory=dict, alias='personProperties')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')
    text_style: TextStyle | None = Field(default=None, alias='textStyle')
    suggested_text_style_changes: dict[str, Any] = Field(default_factory=dict, alias='suggestedTextStyleChanges')


class RichLink(GoogleModel):
    """Bounded Docs rich-link smart-chip payload."""

    rich_link_id: str = Field(alias='richLinkId')
    rich_link_properties: dict[str, Any] = Field(default_factory=dict, alias='richLinkProperties')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')
    text_style: TextStyle | None = Field(default=None, alias='textStyle')
    suggested_text_style_changes: dict[str, Any] = Field(default_factory=dict, alias='suggestedTextStyleChanges')


class Equation(GoogleModel):
    """Equation metadata currently exposed by the Docs paragraph element."""

    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')


class ParagraphElement(GoogleModel):
    """Indexed paragraph child, with typed text and bounded structural variants."""

    start_index: int | None = Field(default=None, alias='startIndex')
    end_index: int | None = Field(default=None, alias='endIndex')
    text_run: TextRun | None = Field(default=None, alias='textRun')
    inline_object_element: dict[str, Any] | None = Field(default=None, alias='inlineObjectElement')
    auto_text: dict[str, Any] | None = Field(default=None, alias='autoText')
    page_break: dict[str, Any] | None = Field(default=None, alias='pageBreak')
    column_break: dict[str, Any] | None = Field(default=None, alias='columnBreak')
    footnote_reference: dict[str, Any] | None = Field(default=None, alias='footnoteReference')
    horizontal_rule: dict[str, Any] | None = Field(default=None, alias='horizontalRule')
    person: Person | None = None
    rich_link: RichLink | None = Field(default=None, alias='richLink')
    equation: Equation | None = None


class Bullet(GoogleModel):
    """List identity and nesting metadata for one paragraph."""

    list_id: str = Field(alias='listId')
    nesting_level: Annotated[int, Field(ge=0)] = Field(default=0, alias='nestingLevel')
    text_style: TextStyle | None = Field(default=None, alias='textStyle')


class Paragraph(GoogleModel):
    """Paragraph style and ordered inline elements."""

    paragraph_style: dict[str, Any] = Field(default_factory=dict, alias='paragraphStyle')
    bullet: Bullet | None = None
    elements: list[ParagraphElement] = Field(default_factory=list)


class SectionStyle(GoogleModel):
    """Common section metadata, preserving additional bounded style fields."""

    model_config = ConfigDict(populate_by_name=True, extra='allow')

    column_separator_style: str | None = Field(default=None, alias='columnSeparatorStyle')
    content_direction: str | None = Field(default=None, alias='contentDirection')
    section_type: str | None = Field(default=None, alias='sectionType')


class SectionBreak(GoogleModel):
    """Section-break payload and its section style."""

    section_style: SectionStyle = Field(default_factory=SectionStyle, alias='sectionStyle')


# Keep recursive references explicit for runtimes that evaluate annotations eagerly.
_StructuralElementRef: TypeAlias = 'StructuralElement'
_TabRef: TypeAlias = 'Tab'


class TableCell(GoogleModel):
    """Indexed table cell with recursively typed structural content."""

    start_index: int | None = Field(default=None, alias='startIndex')
    end_index: int | None = Field(default=None, alias='endIndex')
    content: list[_StructuralElementRef] = Field(default_factory=list)
    table_cell_style: dict[str, Any] = Field(default_factory=dict, alias='tableCellStyle')


class TableRow(GoogleModel):
    """One table row and its ordered cells."""

    start_index: int | None = Field(default=None, alias='startIndex')
    end_index: int | None = Field(default=None, alias='endIndex')
    table_cells: list[TableCell] = Field(default_factory=list, alias='tableCells')
    table_row_style: dict[str, Any] = Field(default_factory=dict, alias='tableRowStyle')


class Table(GoogleModel):
    """Typed table dimensions, rows, and table-level style metadata."""

    rows: int | None = None
    columns: int | None = None
    table_rows: list[TableRow] = Field(default_factory=list, alias='tableRows')
    table_style: dict[str, Any] = Field(default_factory=dict, alias='tableStyle')


class StructuralElement(GoogleModel):
    """Indexed document body element, including paragraph or structural data."""

    start_index: int | None = Field(default=None, alias='startIndex')
    end_index: int | None = Field(default=None, alias='endIndex')
    paragraph: Paragraph | None = None
    table: Table | None = None
    section_break: SectionBreak | None = Field(default=None, alias='sectionBreak')
    table_of_contents: dict[str, Any] | None = Field(default=None, alias='tableOfContents')


class DocumentBody(GoogleModel):
    """Ordered structural elements in a Google document body."""

    content: list[StructuralElement] = Field(default_factory=list)


class Header(DocumentBody):
    """Header segment with its stable id and structural content."""

    header_id: str | None = Field(default=None, alias='headerId')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')


class Footer(DocumentBody):
    """Footer segment with its stable id and structural content."""

    footer_id: str | None = Field(default=None, alias='footerId')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')


class Footnote(DocumentBody):
    """Footnote segment with its stable id and structural content."""

    footnote_id: str | None = Field(default=None, alias='footnoteId')
    suggested_insertion_ids: list[str] = Field(default_factory=list, alias='suggestedInsertionIds')
    suggested_deletion_ids: list[str] = Field(default_factory=list, alias='suggestedDeletionIds')


class NamedStyle(GoogleModel):
    """One named Docs style with paragraph and text style metadata."""

    named_style_type: str = Field(alias='namedStyleType')
    text_style: TextStyle = Field(default_factory=TextStyle, alias='textStyle')
    paragraph_style: dict[str, Any] = Field(default_factory=dict, alias='paragraphStyle')


class NamedStyles(GoogleModel):
    """Document named-style definitions in Google ordering."""

    styles: list[NamedStyle] = Field(default_factory=list)


class ListDefinition(GoogleModel):
    """One list definition retaining bounded list-property payloads."""

    list_properties: dict[str, Any] = Field(default_factory=dict, alias='listProperties')
    suggested_list_properties_changes: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias='suggestedListPropertiesChanges',
    )


class InlineObject(GoogleModel):
    """One inline object definition and its bounded object properties."""

    object_id: str | None = Field(default=None, alias='objectId')
    inline_object_properties: dict[str, Any] = Field(default_factory=dict, alias='inlineObjectProperties')
    suggested_inline_object_properties_changes: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias='suggestedInlineObjectPropertiesChanges',
    )


class PositionedObject(GoogleModel):
    """One positioned object definition and its bounded object properties."""

    object_id: str | None = Field(default=None, alias='objectId')
    positioned_object_properties: dict[str, Any] = Field(default_factory=dict, alias='positionedObjectProperties')
    suggested_positioned_object_properties_changes: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias='suggestedPositionedObjectPropertiesChanges',
    )


class DocumentTab(GoogleModel):
    """All structured collections belonging to one document tab."""

    body: DocumentBody = Field(default_factory=DocumentBody)
    headers: dict[str, Header] = Field(default_factory=dict)
    footers: dict[str, Footer] = Field(default_factory=dict)
    footnotes: dict[str, Footnote] = Field(default_factory=dict)
    document_style: dict[str, Any] = Field(default_factory=dict, alias='documentStyle')
    suggested_document_style_changes: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias='suggestedDocumentStyleChanges',
    )
    named_styles: NamedStyles = Field(default_factory=NamedStyles, alias='namedStyles')
    suggested_named_styles_changes: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        alias='suggestedNamedStylesChanges',
    )
    lists: dict[str, ListDefinition] = Field(default_factory=dict)
    named_ranges: dict[str, dict[str, Any]] = Field(default_factory=dict, alias='namedRanges')
    inline_objects: dict[str, InlineObject] = Field(default_factory=dict, alias='inlineObjects')
    positioned_objects: dict[str, PositionedObject] = Field(default_factory=dict, alias='positionedObjects')


class TabProperties(GoogleModel):
    """Stable identity and hierarchy metadata for one Docs tab."""

    tab_id: TabId = Field(alias='tabId')
    title: str = ''
    index: Annotated[int, Field(ge=0)] = 0
    nesting_level: Annotated[int, Field(ge=0)] = Field(default=0, alias='nestingLevel')
    parent_tab_id: TabId | None = Field(default=None, alias='parentTabId')

    @field_validator('parent_tab_id', mode='before')
    @classmethod
    def blank_parent_tab_means_root(cls, value: object) -> object:
        """Treat Google's empty parent id as a root tab.

        Discovery says a root tab's parent id is empty. ``TabId`` rejects that
        empty string, which would otherwise fail the whole document read.
        """
        if value == '':
            return None
        return value


class Tab(GoogleModel):
    """Recursive Docs tab node containing one document tab and child tabs."""

    tab_properties: TabProperties = Field(alias='tabProperties')
    document_tab: DocumentTab = Field(default_factory=DocumentTab, alias='documentTab')
    child_tabs: list[_TabRef] = Field(default_factory=list, alias='childTabs')


class DocumentTree(GoogleModel):
    """Full tab tree plus documented first-tab compatibility aliases."""

    document_id: str = Field(alias='documentId')
    title: str = ''
    revision_id: str | None = Field(default=None, alias='revisionId')
    tabs: list[Tab] = Field(default_factory=list)
    # These legacy fields are convenience aliases for the first returned tab.
    body: DocumentBody = Field(default_factory=DocumentBody)
    named_styles: NamedStyles = Field(default_factory=NamedStyles, alias='namedStyles')
    document_style: dict[str, Any] = Field(default_factory=dict, alias='documentStyle')

    @model_validator(mode='after')
    def apply_first_tab_aliases(self) -> Self:
        """Keep legacy top-level fields synchronized to the first document tab."""
        if self.tabs:
            first = self.tabs[0].document_tab
            self.body = first.body
            self.named_styles = first.named_styles
            self.document_style = first.document_style
        return self


class DocumentFragment(GoogleModel):
    """Range from one selected document-tab body and source revision context."""

    document_id: str = Field(alias='documentId')
    title: str = ''
    revision_id: str | None = Field(default=None, alias='revisionId')
    tab_id: TabId | None = Field(default=None, alias='tabId')
    start_index: PositiveIndex = Field(alias='startIndex')
    end_index: PositiveIndex = Field(alias='endIndex')
    body: DocumentBody = Field(default_factory=DocumentBody)
    named_styles: NamedStyles = Field(default_factory=NamedStyles, alias='namedStyles')


class IndexedRange(BaseModel):
    """Positive half-open Google Docs range."""

    model_config = ConfigDict(extra='forbid')

    start_index: PositiveIndex
    end_index: PositiveIndex

    @model_validator(mode='after')
    def require_ordered_range(self) -> Self:
        """Require a non-empty half-open range."""
        if self.end_index <= self.start_index:
            raise ValueError('end_index must be greater than start_index')
        return self


class InsertTextOperation(BaseModel):
    """Insert text at one structural index with optional inline style."""

    model_config = ConfigDict(extra='forbid')

    op: Literal['insert_text']
    index: PositiveIndex
    text: str
    style: TextStyleInput | None = None


class DeleteRangeOperation(IndexedRange):
    """Delete one half-open structural range."""

    op: Literal['delete_range']


class CreateTableOperation(BaseModel):
    """Insert a table with positive dimensions at one structural index."""

    model_config = ConfigDict(extra='forbid')

    op: Literal['create_table']
    rows: PositiveInt
    columns: PositiveInt
    index: PositiveIndex


class InsertImageOperation(BaseModel):
    """Insert a URL image, or clearly represent unsupported base64 input."""

    model_config = ConfigDict(extra='forbid')

    op: Literal['insert_image']
    index: PositiveIndex
    url: str | None = None
    base64_data: str | None = None
    width_pt: PositiveFloat | None = None
    height_pt: PositiveFloat | None = None

    @model_validator(mode='after')
    def require_one_source(self) -> Self:
        """Require exactly one image source and paired optional dimensions."""
        if bool(self.url) == bool(self.base64_data):
            raise ValueError('insert_image requires exactly one of url or base64_data')
        if (self.width_pt is None) != (self.height_pt is None):
            raise ValueError('width_pt and height_pt must be provided together')
        return self


class ApplyStyleOperation(IndexedRange):
    """Apply non-empty inline style fields to one structural range."""

    op: Literal['apply_style']
    style: TextStyleInput

    @model_validator(mode='after')
    def require_nonempty_style(self) -> Self:
        """Require at least one explicit style field for an update."""
        if not self.style.model_dump(exclude_none=True):
            raise ValueError('style must contain at least one field')
        return self


TypedUpdateOperation = Annotated[
    InsertTextOperation | DeleteRangeOperation | CreateTableOperation | InsertImageOperation | ApplyStyleOperation,
    Field(discriminator='op'),
]


class UpdateOperation(RootModel[TypedUpdateOperation]):
    """One discriminated typed Google Docs update operation."""


class ReplaceOptions(BaseModel):
    """Controls case matching and optional tab selection for replace_text."""

    model_config = ConfigDict(extra='forbid')

    match_case: bool = False
    tab_ids: list[TabId] = Field(default_factory=list)


class ReplaceReport(BaseModel):
    """Summary returned after a Docs replaceAllText request."""

    success: bool = True
    document_id: str
    occurrences_changed: int = 0
    revision_id: str | None = None
    write_control: dict[str, Any] = Field(default_factory=dict)


class BatchResult(BaseModel):
    """Summary of a generic Docs batchUpdate response."""

    success: bool = True
    document_id: str
    operation_count: int
    request_count: int
    replies: list[dict[str, Any]] = Field(default_factory=list)
    revision_id: str | None = None
    write_control: dict[str, Any] = Field(default_factory=dict)


class ExportResult(BaseModel):
    """JSON-safe synchronous export payload."""

    success: bool = True
    document_id: str
    filename: str
    mime_type: str
    size_bytes: int
    data_base64: str


class ThumbnailOptions(BaseModel):
    """Strict caller-selected thumbnail response cap.

    Drive does not document a safe width parameter for signed ``thumbnailLink``
    URLs, so this model intentionally controls bytes rather than URL rewriting.
    """

    model_config = ConfigDict(extra='forbid')

    max_size_bytes: Annotated[int, Field(ge=1, le=THUMBNAIL_MAX_BYTES)] = THUMBNAIL_MAX_BYTES


class ThumbnailResult(BaseModel):
    """JSON-safe Drive thumbnail and non-sensitive source metadata."""

    success: bool = True
    document_id: str
    media_type: str
    size_bytes: int
    data_base64: str
    source: dict[str, str]


class PermissionDetail(GoogleModel):
    """Documented inherited or shared-drive context for one permission."""

    permission_type: str | None = Field(default=None, min_length=1, max_length=64, alias='permissionType')
    role: str | None = Field(default=None, min_length=1, max_length=64)
    inherited: bool | None = None
    inherited_from: str | None = Field(default=None, min_length=1, max_length=1024, alias='inheritedFrom')


class PermissionSummaryItem(GoogleModel):
    """Bounded identity and role fields from one Drive permission."""

    id: str = Field(min_length=1, max_length=1024)
    type: str = Field(min_length=1, max_length=64)
    role: str = Field(min_length=1, max_length=64)
    display_name: str | None = Field(default=None, max_length=1024, alias='displayName')
    email_address: str | None = Field(default=None, max_length=320, alias='emailAddress')
    domain: str | None = Field(default=None, max_length=253)
    expiration_time: str | None = Field(default=None, max_length=64, alias='expirationTime')
    deleted: bool | None = None
    allow_file_discovery: bool | None = Field(default=None, alias='allowFileDiscovery')
    permission_details: list[PermissionDetail] = Field(
        default_factory=list,
        max_length=100,
        alias='permissionDetails',
    )


class PermissionsSummary(BaseModel):
    """Bounded paginated Drive permission summary for one document."""

    document_id: DocumentId
    permissions: list[PermissionSummaryItem] = Field(default_factory=list, max_length=1000)
    count: Annotated[int, Field(ge=0)]
    truncated: bool = False


class JobStatus(BaseModel):
    """Polling envelope for an in-process asynchronous export."""

    success: bool = False
    code: str
    job_id: str
    status: Literal['running', 'done', 'failed']
    tool: str = ''
    message: str = ''
    result: Any = None


def _location_tokens() -> frozenset[str]:
    """Return schema field names and aliases, excluding caller-chosen map keys."""
    tokens: set[str] = set()
    for value in globals().values():
        if isinstance(value, type) and issubclass(value, BaseModel):
            for name, field in value.model_fields.items():
                tokens.add(name)
                if isinstance(field.alias, str):
                    tokens.add(field.alias)
    return frozenset(tokens)


def schema_mismatch_path(loc: tuple[Any, ...] | list[Any]) -> str:
    """Join a validation location without document text or resource ids.

    Integer indexes and known schema tokens stay. Any other segment, including
    a named-range name or header id used as a map key, becomes ``*``.
    """
    tokens = _location_tokens()
    parts: list[str] = []
    for part in loc:
        if isinstance(part, int) and not isinstance(part, bool):
            parts.append(str(part))
        elif isinstance(part, str) and part in tokens:
            parts.append(part)
        else:
            parts.append('*')
    return '.'.join(parts)
